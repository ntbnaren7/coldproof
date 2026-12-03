"""A script stand-in for a signing temperature logger ("L2 in shape", HANDOFF 8.3).

Files under LOGGER_HOME (default: logger_sim/):
    keys/<device>.key.pem   private key, mode 0600, never uploaded (rule 16)
    keys/<device>.pub.pem   public key, registered with the server (POST /devices)
    state/<device>/<shipment>.jsonl   append-only signed chain, one envelope per line
"""

import json
import os
from pathlib import Path

from app import chain, crypto

DEFAULT_HOME = Path(__file__).resolve().parent


class LoggerError(RuntimeError):
    pass


def home() -> Path:
    return Path(os.environ.get("LOGGER_HOME", DEFAULT_HOME))


class Logger:
    def __init__(self, device_id: str, base: Path | None = None):
        if not chain.valid_id(device_id):
            raise LoggerError(f"bad device id {device_id!r}: use {chain.ID_RE.pattern}")
        self.device_id = device_id
        self.base = base or home()
        self.key_path = self.base / "keys" / f"{device_id}.key.pem"
        self.pub_path = self.base / "keys" / f"{device_id}.pub.pem"

    # --- keys ---------------------------------------------------------------------------

    def init(self, force: bool = False) -> str:
        if self.key_path.exists() and not force:
            raise LoggerError(f"{self.device_id} already has a key; use --force to replace it")
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        key = crypto.generate_private_key()
        # Write to a fresh 0600 temp file (O_EXCL + O_NOFOLLOW: never an existing file or a
        # planted symlink), then atomically replace: the key is never readable by others.
        tmp = self.key_path.with_name(f".{self.key_path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(crypto.private_pem(key))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.key_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        pub = crypto.public_pem(key)
        self.pub_path.write_text(pub)
        return pub

    def _key(self):
        if not self.key_path.exists():
            raise LoggerError(f"no key for {self.device_id}; run init first")
        return crypto.load_private(self.key_path.read_bytes())

    def public_key(self) -> str:
        if not self.pub_path.exists():
            raise LoggerError(f"no key for {self.device_id}; run init first")
        return self.pub_path.read_text()

    # --- chain --------------------------------------------------------------------------

    def chain_path(self, shipment_id: str) -> Path:
        if not chain.valid_id(shipment_id):
            raise LoggerError(f"bad shipment id {shipment_id!r}: use {chain.ID_RE.pattern}")
        return self.base / "state" / self.device_id / f"{shipment_id}.jsonl"

    def start(self, shipment_id: str, force: bool = False) -> Path:
        p = self.chain_path(shipment_id)
        if p.exists() and not force:
            raise LoggerError(f"chain for {shipment_id} already started")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
        return p

    def envelopes(self, shipment_id: str) -> list[dict]:
        p = self.chain_path(shipment_id)
        if not p.exists():
            raise LoggerError(f"chain for {shipment_id} not started")
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def _append(self, shipment_id: str, *, ts: int, type: str, temp_mC: int,
                challenge_code: str | None = None) -> dict:
        envs = self.envelopes(shipment_id)
        if envs:
            last = envs[-1]["record"]
            seq, prev = last["seq"] + 1, envs[-1]["hash"]
            if ts < last["ts"]:
                raise LoggerError("logger clock cannot go backwards")
        else:
            seq, prev = 0, chain.genesis_hash(shipment_id, self.device_id)
        rec = chain.make_record(device_id=self.device_id, shipment_id=shipment_id, seq=seq,
                                ts=ts, type=type, temp_mC=temp_mC, prev_hash=prev,
                                challenge_code=challenge_code)
        env = chain.seal(rec, self._key())
        with open(self.chain_path(shipment_id), "a") as f:
            f.write(json.dumps(env, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return env

    def read(self, shipment_id: str, temp_mC: int, ts: int) -> dict:
        return self._append(shipment_id, ts=ts, type="reading", temp_mC=temp_mC)

    def sign_challenge(self, shipment_id: str, code: str, ts: int) -> dict:
        """Sign a server-issued scan code into the chain (G2). Carries the latest temperature."""
        readings = [e for e in self.envelopes(shipment_id) if e["record"]["type"] == "reading"]
        if not readings:
            raise LoggerError("no reading yet: start logging before the first scan")
        return self._append(shipment_id, ts=ts, type="checkpoint",
                            temp_mC=readings[-1]["record"]["temp_mC"], challenge_code=code)

    def verify(self, shipment_id: str) -> chain.ChainResult:
        return chain.verify(self.envelopes(shipment_id), self.public_key(),
                            shipment_id=shipment_id, device_id=self.device_id)

    def overwrite_for_demo(self, shipment_id: str, envelopes: list[dict]) -> None:
        """Rewrite the stored file as-is (used only by the 'tamper' demo command)."""
        self.chain_path(shipment_id).write_text(
            "".join(json.dumps(e, sort_keys=True) + "\n" for e in envelopes))
