"""
Parse pasted / uploaded account lists into records ready to create.

The real-world input is a combo list: one account per line, usually
``email:password``, sometimes with a TOTP secret and a region code appended.
People paste these from very differently formatted files, so the parser is
forgiving about the delimiter but strict about the result -- a line that does
not yield a valid email and a non-empty password is reported, not guessed at.
"""

import csv
import io
import re

from django.core.validators import validate_email
from django.core.exceptions import ValidationError

# Candidate delimiters, in the order we try to auto-detect them.
DELIMITERS = {
    "colon": ":",
    "comma": ",",
    "pipe": "|",
    "tab": "\t",
    "semicolon": ";",
}

# A base32 authenticator secret: A-Z and 2-7, length a multiple-ish of 8.
_TOTP_RE = re.compile(r"^[A-Z2-7]{16,}$")


def _detect_delimiter(line):
    for char in (":", ",", "|", "\t", ";"):
        if char in line:
            return char
    return None


def _looks_like_totp(value):
    return bool(_TOTP_RE.match(value.replace(" ", "").upper()))


def parse_accounts(text, delimiter="auto", known_region_codes=None):
    """
    Turn raw text into (records, errors).

    records: list of dicts {email, password, auth_key, region_code, line_no}
    errors:  list of "line N: reason" strings

    A line with more fields than expected is handled gently: a trailing field
    that looks like a region code or a TOTP secret is peeled off, and anything
    left between the email and those is treated as the password (so a password
    that happens to contain the delimiter still survives the common case).
    """
    known_region_codes = {c.lower() for c in (known_region_codes or [])}
    records = []
    errors = []
    seen_emails = set()

    fixed_delim = DELIMITERS.get(delimiter)  # None when "auto"

    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        delim = fixed_delim or _detect_delimiter(line)
        if not delim:
            errors.append(
                f"line {line_no}: could not find a separator between email and "
                f"password ({raw.strip()[:60]!r})"
            )
            continue

        parts = [p.strip() for p in line.split(delim)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            errors.append(f"line {line_no}: expected email{delim}password")
            continue

        email = parts[0].lower()
        region_code = ""
        auth_key = ""
        rest = parts[1:]

        # Peel a region code off the end if we recognise it.
        if len(rest) > 1 and rest[-1].lower() in known_region_codes:
            region_code = rest.pop().lower()

        # Peel a TOTP secret off the (new) end if it looks like one.
        if len(rest) > 1 and _looks_like_totp(rest[-1]):
            auth_key = rest.pop().replace(" ", "").upper()

        # Whatever is left is the password (rejoined if it contained the delim).
        password = delim.join(rest)

        try:
            validate_email(email)
        except ValidationError:
            errors.append(f"line {line_no}: {email!r} is not a valid email")
            continue

        if not password:
            errors.append(f"line {line_no}: empty password")
            continue

        if email in seen_emails:
            errors.append(f"line {line_no}: {email} is repeated in this list")
            continue
        seen_emails.add(email)

        records.append(
            {
                "email": email,
                "password": password,
                "auth_key": auth_key,
                "region_code": region_code,
                "line_no": line_no,
            }
        )

    return records, errors


def parse_uploaded_file(uploaded, delimiter="auto", known_region_codes=None):
    """
    Read an uploaded .txt/.csv into the same records as parse_accounts.

    A real CSV with a header row is handled by name; anything else falls back
    to the line parser so an arbitrary paste in a .txt still works.
    """
    raw = uploaded.read()
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig", errors="replace")
    else:
        text = raw

    name = (getattr(uploaded, "name", "") or "").lower()
    if name.endswith(".csv"):
        header_records, header_errors = _parse_csv_with_header(
            text, known_region_codes
        )
        if header_records or header_errors:
            return header_records, header_errors

    return parse_accounts(text, delimiter=delimiter,
                          known_region_codes=known_region_codes)


def _parse_csv_with_header(text, known_region_codes):
    """Parse a CSV whose first row names columns (email, password, ...)."""
    try:
        reader = csv.DictReader(io.StringIO(text))
    except csv.Error:
        return [], []

    if not reader.fieldnames:
        return [], []

    lowered = {name.lower().strip(): name for name in reader.fieldnames}
    email_col = next((lowered[k] for k in ("email", "e-mail", "username") if k in lowered), None)
    pass_col = next((lowered[k] for k in ("password", "pass", "pwd") if k in lowered), None)
    if not email_col or not pass_col:
        return [], []  # not a recognisable header CSV; let the line parser try

    totp_col = next((lowered[k] for k in ("auth_key", "totp", "2fa", "secret") if k in lowered), None)
    region_col = next((lowered[k] for k in ("region", "region_code", "country") if k in lowered), None)
    known = {c.lower() for c in (known_region_codes or [])}

    records, errors, seen = [], [], set()
    for i, row in enumerate(reader, start=2):  # row 1 is the header
        email = (row.get(email_col) or "").strip().lower()
        password = (row.get(pass_col) or "").strip()
        if not email and not password:
            continue
        try:
            validate_email(email)
        except ValidationError:
            errors.append(f"row {i}: {email!r} is not a valid email")
            continue
        if not password:
            errors.append(f"row {i}: empty password")
            continue
        if email in seen:
            errors.append(f"row {i}: {email} is repeated")
            continue
        seen.add(email)

        region_code = (row.get(region_col) or "").strip().lower() if region_col else ""
        if region_code and region_code not in known:
            region_code = ""
        records.append(
            {
                "email": email,
                "password": password,
                "auth_key": (row.get(totp_col) or "").strip().replace(" ", "").upper() if totp_col else "",
                "region_code": region_code,
                "line_no": i,
            }
        )

    return records, errors
