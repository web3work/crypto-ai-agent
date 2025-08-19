from __future__ import annotations
import os, time, math, signal, logging
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Tuple
from urllib.parse import urlencode
import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("crypto-agent")

class Config(BaseModel):
    symbols: List[str] = Field(...)
    price_above_usd: float = 0.0
    price_below_usd: float = 0.0
    z_threshold: float = 2.0
    sma_short: int = 5
    sma_long: int = 15
    poll_interval_sec: int = 60
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    include_sentiment: bool = True
    once: bool = False

    @staticmethod
    def from_env() -> "Config":
        load_dotenv()
        symbols_env = os.getenv("SYMBOLS", "bitcoin,ethereum")
        symbols = [s.strip() for s in symbols_env.split(",") if s.strip()]
        return Config(
            symbols=symbols,
            price_above_usd=float(os.getenv("PRICE_ABOVE_USD", "0")),
            price_below_usd=float(os.getenv("PRICE_BELOW_USD", "0")),
            z_threshold=float(os.getenv("Z_THRESHOLD", "2.0")),
            sma_short=int(os.getenv("SMA_SHORT", "5")),
            sma_long=int(os.getenv("SMA_LONG", "15")),
            poll_interval_sec=int(os.getenv("POLL_INTERVAL_SEC", "60")),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID") or None,
            include_sentiment=os.getenv("INCLUDE_SENTIMENT", "true").lower() in ["1","true","yes","y"],
        )

@dataclass
class PricePoint:
    ts: float
    usd: float

@dataclass
class Series:
    points: List[PricePoint] = field(default_factory=list)
    max_points: int = 500
    def add(self, ts: float, usd: float):
        self.points.append(PricePoint(ts, usd))
        if len(self.points) > self.max_points:
            self.points = self.points[-self.max_points:]
    def sma(self, minutes: int, interval_sec: int) -> Optional[float]:
        n = max(1, int((minutes * 60) / max(1, interval_sec)))
        data = [p.usd for p in self.points[-n:]]
        return sum(data) / len(data) if data else None
    def z_score(self, window: int = 30) -> Optional[float]:
        data = [p.usd for p in self.points[-window:]]
        if len(data) < 5: return None
        mean = sum(data)/len(data)
        var = sum((x-mean)**2 for x in data)/len(data)
        std = math.sqrt(var)
        return (data[-1]-mean)/std if std else 0.0

class CoinGecko:
    BASE = "https://api.coingecko.com/api/v3/simple/price"
    @staticmethod
    def prices(ids: List[str]) -> Dict[str, float]:
        url = f"{CoinGecko.BASE}?{urlencode({'ids':','.join(ids),'vs_currencies':'usd'})}"
        r = requests.get(url, timeout=10); r.raise_for_status()
        return {k: float(v.get("usd", 0.0)) for k,v in r.json().items()}

class AltFearGreed:
    URL = "https://api.alternative.me/fng/?limit=1&format=json"
    @staticmethod
    def latest() -> Optional[Tuple[int,str]]:
        try:
            r = requests.get(AltFearGreed.URL, timeout=10); r.raise_for_status()
            d = r.json().get("data",[{}])[0]
            return int(d.get("value")), d.get("value_classification","")
        except: return None

class Telegram:
    def __init__(self, token, chat_id): self.token, self.chat_id = token, chat_id
    def send(self, text): 
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id":self.chat_id,"text":text},timeout=10)
            return r.ok
        except Exception as e: logger.warning(f"Telegram send failed: {e}"); return False

class Agent:
    def __init__(self, cfg: Config):
        self.cfg, self.series = cfg, {s: Series() for s in cfg.symbols}
        self.tg = Telegram(cfg.telegram_bot_token, cfg.telegram_chat_id) if cfg.telegram_bot_token and cfg.telegram_chat_id else None
    def alert(self,msg):
        logger.info(f"ALERT: {msg}")
        if self.tg and not self.tg.send(msg): logger.warning("Telegram failed.")
    def tick(self):
        prices = CoinGecko.prices(self.cfg.symbols)
        fng_text = ""
        if self.cfg.include_sentiment:
            fng = AltFearGreed.latest()
            if fng: fng_text = f" | F&G: {fng[0]} ({fng[1]})"
        for sid,price in prices.items():
            ts=time.time(); s=self.series[sid]; s.add(ts,price)
            if self.cfg.price_above_usd and price>=self.cfg.price_above_usd:
                self.alert(f"{sid} >= ${self.cfg.price_above_usd:.2f} (now ${price:.2f}){fng_text}")
            if self.cfg.price_below_usd and price<=self.cfg.price_below_usd:
                self.alert(f"{sid} <= ${self.cfg.price_below_usd:.2f} (now ${price:.2f}){fng_text}")
            z=s.z_score()
            if z is not None and abs(z)>=self.cfg.z_threshold:
                self.alert(f"{sid} unusual move {'↑' if z>0 else '↓'} | z={z:.2f} | ${price:.2f}{fng_text}")
            sma_s,sma_l=s.sma(self.cfg.sma_short,self.cfg.poll_interval_sec),s.sma(self.cfg.sma_long,self.cfg.poll_interval_sec)
            if sma_s and sma_l:
                self.alert(f"{sid} trend: {'bullish' if sma_s>=sma_l else 'bearish'} | SMA{self.cfg.sma_short}={sma_s:.2f}, SMA{self.cfg.sma_long}={sma_l:.2f} | ${price:.2f}{fng_text}")
        logger.info(", ".join([f"{k}: ${v:.2f}" for k,v in prices.items()])+fng_text)
    def run(self):
        logger.info("Agent started. Ctrl+C to stop.")
        if self.cfg.once: return self.tick()
        while True:
            start=time.time()
            try: self.tick()
            except Exception as e: logger.warning(f"Error: {e}"); time.sleep(10)
            time.sleep(max(1,self.cfg.poll_interval_sec-int(time.time()-start)))

def parse_flags(cfg):
    import argparse; p=argparse.ArgumentParser(); p.add_argument("--once",action="store_true")
    args=p.parse_args(); cfg.once=args.once; return cfg

def main():
    try: cfg=parse_flags(Config.from_env())
    except ValidationError as e: logger.error(f"Invalid config: {e}"); return
    if cfg.sma_short>=cfg.sma_long: logger.warning("SMA_SHORT>=SMA_LONG; noisy signals.")
    Agent(cfg).run()

if __name__=="__main__": main()
