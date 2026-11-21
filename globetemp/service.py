import json
import logging
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from . import config, open_meteo
from .grid import Grid, latitude_estimate

log = logging.getLogger('globetemp')

DAY = 86400


def current_hour_iso(now=None):
    """Hora cheia em UTC, no formato do Open-Meteo (`2026-11-02T17:00`)."""
    dt = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:00')


class TemperatureService:
    """Mantém a última série horária de temperatura e decide quando buscar dados novos.

    Uma thread em segundo plano busca no Open-Meteo quando o intervalo vence, quando uma
    atualização é forçada ou enquanto ainda não houver dado real. O resultado fica em
    memória (para a API) e em disco (para sobreviver a reinícios sem gastar cota).
    """

    def __init__(
        self,
        grid=None,
        fetch_chunk=open_meteo.fetch_chunk,
        cache_file=config.CACHE_FILE,
        pause=config.CHUNK_PAUSE,
        start=True,
    ):
        self.grid = grid or Grid()
        self.fetch_chunk = fetch_chunk
        self.cache_file = Path(cache_file) if cache_file else None
        self.pause = pause
        self.interval = config.DEFAULT_INTERVAL_MIN

        self._lock = threading.Lock()
        self._refresh_now = threading.Event()
        self._backoff_until = 0.0
        self._failures = 0
        self._force = False
        self._last_forced = 0.0
        self._partial = {}  # localização -> {horário: temperatura}
        self._partial_started = 0.0
        self._usage = []  # (instante, localizações consultadas), só das últimas 24 h
        self.usage_file = None
        if self.cache_file:
            self.usage_file = self.cache_file.with_name(self.cache_file.stem + '-usage.json')
        self.refreshing = False

        self._grid_payload = None
        self._stats = []
        self.source = 'synthetic'
        self.last_update = time.time()

        self._load_usage()

        # Usa o cache em disco se houver; senão, preenchimento sintético imediato para a
        # UI já ter dados no primeiro carregamento.
        if not self._load_cache():
            self._apply([current_hour_iso()], self.grid.synthetic(), 'synthetic')

        # Os dados reais são buscados em segundo plano para o servidor subir na hora.
        if start:
            threading.Thread(target=self._refresh_loop, daemon=True).start()

    # ─── Cache em disco ────────────────────────────────────────────────────────
    def _load_cache(self):
        if not self.cache_file or not self.cache_file.exists():
            return False
        try:
            saved = json.loads(self.cache_file.read_text(encoding='utf-8'))
            times = list(saved['times'])
            series = {(la, ln): list(s) for la, ln, s in saved['temps']}
            if set(series) != set(self.grid.unique_coords):
                log.info('Cache ignorado: a grade mudou desde que foi salvo.')
                return False
            if not times or any(len(s) != len(times) for s in series.values()):
                raise ValueError('séries de tamanho diferente dos horários')
            self._apply(times, series, 'open-meteo', updated_at=float(saved['last_update']))
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning('Cache inválido em %s: %s', self.cache_file, e)
            return False
        age_min = (time.time() - self.last_update) / 60
        log.info('Dados carregados do cache (%.0f min atrás).', age_min)
        return True

    def _save_cache(self, times, series):
        if not self.cache_file:
            return
        data = {
            'last_update': self.last_update,
            'times': times,
            'temps': [[la, ln, series[(la, ln)]] for la, ln in self.grid.unique_coords],
        }
        tmp = self.cache_file.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps(data), encoding='utf-8')
            tmp.replace(self.cache_file)  # troca atômica: nunca deixa um cache pela metade
        except OSError as e:
            log.warning('Não foi possível salvar o cache: %s', e)

    def _load_usage(self):
        """Recupera o registro de cota, para um reinício não zerar o teto de 24 h."""
        if not self.usage_file or not self.usage_file.exists():
            return
        try:
            saved = json.loads(self.usage_file.read_text(encoding='utf-8'))
            now = time.time()
            # Um instante no futuro (relógio ajustado) conta como agora, para não travar além de 24 h
            usage = [(min(float(t), now), int(n)) for t, n in saved]
        except (OSError, ValueError, TypeError) as e:
            log.warning('Registro de cota inválido em %s: %s', self.usage_file, e)
            return
        self._usage = sorted((t, n) for t, n in usage if now - t < DAY and n > 0)
        if self._usage:
            log.info('Cota recuperada: %s localizações nas últimas 24 h.', sum(n for _, n in self._usage))

    def _record_usage(self, count):
        """Registra uma consulta e grava o registro na hora (sobrevive a quedas no meio da rodada)."""
        now = time.time()
        self._usage = [(t, n) for t, n in self._usage if now - t < DAY]
        self._usage.append((now, count))
        if not self.usage_file:
            return
        tmp = self.usage_file.with_suffix('.tmp')
        try:
            tmp.write_text(json.dumps(self._usage), encoding='utf-8')
            tmp.replace(self.usage_file)
        except OSError as e:
            log.warning('Não foi possível salvar o registro de cota: %s', e)

    # ─── Busca ─────────────────────────────────────────────────────────────────
    def _fetch_real_temps(self):
        """Busca as localizações que faltam na rodada atual. Devolve (horários, séries) ou None.

        Chunks já baixados ficam em `self._partial`: se a rodada falhar no meio, a próxima
        tentativa só busca o que falta, sem gastar a cota de novo.
        """
        if time.time() - self._partial_started > config.PARTIAL_MAX_AGE:
            self._partial = {}
        if not self._partial:
            self._partial_started = time.time()

        missing = [c for c in self.grid.unique_coords if c not in self._partial]
        try:
            for i in range(0, len(missing), config.CHUNK):
                chunk = missing[i : i + config.CHUNK]
                self._record_usage(len(chunk))
                vals = self.fetch_chunk(chunk)
                if len(vals) != len(chunk):
                    vals = (list(vals) + [{}] * len(chunk))[: len(chunk)]
                for coord, v in zip(chunk, vals, strict=True):
                    self._partial[coord] = v
                if self.pause and i + config.CHUNK < len(missing):
                    time.sleep(self.pause)
        except HTTPError as e:
            if e.code == 429:
                wait = max(config.RATE_LIMIT_BACKOFF, open_meteo.retry_after_seconds(e))
                log.warning('Open-Meteo limitou as requisições (429). Nova tentativa em %ss.', wait)
            else:
                wait = self._error_backoff()
                log.warning('Erro HTTP do Open-Meteo: %s. Nova tentativa em %ss.', e, wait)
            self._backoff_until = time.time() + wait
            return None
        except Exception as e:
            wait = self._error_backoff()
            self._backoff_until = time.time() + wait
            log.warning('Falha ao buscar no Open-Meteo: %s. Nova tentativa em %ss.', e, wait)
            return None

        fetched, self._partial = self._partial, {}
        # Lotes buscados em horas diferentes têm janelas deslocadas: fica só com os
        # horários que todas as localizações com dados trouxeram.
        windows = [set(v) for v in fetched.values() if v]
        times = sorted(set.intersection(*windows)) if windows else []
        if not times:
            wait = self._error_backoff()
            self._backoff_until = time.time() + wait
            log.warning('Open-Meteo não devolveu nenhum horário em comum. Nova tentativa em %ss.', wait)
            return None

        series = {}
        for coord in self.grid.unique_coords:
            values = fetched[coord]
            estimate = latitude_estimate(coord[0])
            # Preenche amostras faltantes (falhas raras) com uma estimativa por latitude
            series[coord] = [values[t] if values.get(t) is not None else estimate for t in times]
        return times, series

    def _error_backoff(self):
        self._failures += 1
        return min(config.ERROR_BACKOFF_MAX, config.ERROR_BACKOFF_BASE * 2 ** (self._failures - 1))

    # ─── Cota ──────────────────────────────────────────────────────────────────
    def budget_wait(self, now=None):
        """Segundos até uma rodada completa caber no teto de 24 h (0 = já cabe).

        O registro é gravado em disco a cada lote, então reiniciar o servidor não o zera.
        """
        now = time.time() if now is None else now
        self._usage = [(t, n) for t, n in self._usage if now - t < DAY]
        excess = sum(n for _, n in self._usage) + len(self.grid.unique_coords) - config.DAILY_LOCATION_BUDGET
        for t, n in self._usage:  # do mais antigo ao mais novo: espera os mais antigos vencerem
            if excess <= 0:
                break
            excess -= n
            if excess <= 0:
                return math.ceil(t + DAY - now)
        return 0

    # ─── Estado ────────────────────────────────────────────────────────────────
    def _apply(self, times, series, source, updated_at=None):
        payload = self.grid.payload(times, series)
        stats = self.grid.stats_series(times, series)
        with self._lock:
            self._grid_payload = payload
            self._stats = stats
            self.source = source
            self.last_update = updated_at if updated_at is not None else time.time()

    def refresh_once(self):
        """Executa uma busca agora. Devolve True se aplicou dados novos."""
        with self._lock:
            self._force = False
            self.refreshing = True
        try:
            result = self._fetch_real_temps()
        finally:
            self.refreshing = False
        if result is None:
            return False
        times, series = result
        self._failures = 0
        self._backoff_until = 0.0
        self._apply(times, series, 'open-meteo')
        self._save_cache(times, series)
        now = current_hour_iso()
        k = max((i for i, t in enumerate(times) if t <= now), default=0)
        log.info(
            'Temperaturas reais atualizadas (%s horários). Agora: mín %s  média %s  máx %s',
            len(times),
            self._stats[k]['min'],
            self._stats[k]['avg'],
            self._stats[k]['max'],
        )
        return True

    def is_due(self, now=None):
        now = time.time() if now is None else now
        if now < self._backoff_until or self.budget_wait(now) > 0:
            return False
        if self._force or self.source != 'open-meteo':
            return True  # forçado, ou ainda sem dado real
        return (now - self.last_update) >= self.interval * 60

    def _refresh_loop(self):
        while True:
            if self.is_due():
                self.refresh_once()

            # Verifica logo enquanto faltar dado real; relaxa quando já tiver.
            timeout = 20 if self.source != 'open-meteo' else 30
            if self._backoff_until > time.time():
                timeout = max(1, min(timeout, self._backoff_until - time.time()))
            self._refresh_now.wait(timeout=timeout)
            self._refresh_now.clear()

    # ─── API pública ───────────────────────────────────────────────────────────
    def request_refresh(self):
        """Pede uma atualização imediata. Devolve (situação, segundos_para_poder_de_novo).

        A situação é `queued` (aceito), `cooldown` (cedo demais ou sem cota) ou `in_progress`
        (já há uma rodada em andamento: os dados novos vêm dela, sem gastar cota de novo).
        """
        with self._lock:
            if self.refreshing:
                return 'in_progress', 0
            now = time.time()
            wait = max(self._last_forced + config.FORCE_COOLDOWN, self._backoff_until) - now
            wait = max(wait, self.budget_wait(now))
            if wait > 0:
                return 'cooldown', math.ceil(wait)
            self._last_forced = now
            self._force = True
        self._refresh_now.set()
        return 'queued', config.FORCE_COOLDOWN

    def set_interval(self, minutes):
        self.interval = max(config.MIN_INTERVAL_MIN, min(config.MAX_INTERVAL_MIN, int(minutes)))
        self._refresh_now.set()  # reavalia o prazo com o novo intervalo
        return self.interval

    def get_data(self):
        now = time.time()
        with self._lock:
            if self.source == 'open-meteo':
                next_update = self.last_update + self.interval * 60
            else:
                next_update = now  # ainda buscando dado real; verifica de novo em breve
            next_update = max(next_update, self._backoff_until, now + config.MIN_NEXT_UPDATE)
            return {
                'grid': self._grid_payload,
                'stats': self._stats,
                'interval': self.interval,
                'interval_min': config.MIN_INTERVAL_MIN,
                'interval_max': config.MAX_INTERVAL_MIN,
                'last_update': self.last_update,
                'next_update': next_update,
                'refreshing': self.refreshing,
                'retrying': now < self._backoff_until,
                'source': self.source,
            }
