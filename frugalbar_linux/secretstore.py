"""Credentials stay in the desktop Secret Service, never the preferences file."""
import shutil
import subprocess


def available() -> bool:
    return shutil.which("secret-tool") is not None


def read_secret(provider: str, *, strict=False) -> str | None:
    if not available():
        return None
    try:
        result = subprocess.run(
            ["secret-tool", "lookup", "application", "frugalbar-linux", "provider", provider],
            capture_output=True, check=False, text=True, timeout=3,
        )
        if strict and result.returncode and (result.returncode != 1 or result.stderr):
            from .credentials import CredentialReadError
            raise CredentialReadError()
        return result.stdout.strip() or None if result.returncode == 0 else None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        if strict:
            from .credentials import CredentialReadError
            raise CredentialReadError() from None
        return None


def save_secret(provider: str, value: str) -> bool:
    if not available():
        return False
    command = ["secret-tool", "store", "--label=FrugalBar Linux: " + provider] if value else ["secret-tool", "clear"]
    try:
        result = subprocess.run(
            command + ["application", "frugalbar-linux", "provider", provider],
            input=value, capture_output=True, check=False, text=True, timeout=30,
        )
        return result.returncode == 0
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return False
