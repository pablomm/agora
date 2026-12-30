"""Normalization, validation, and deterministic ID helpers for Agora investigations."""

from __future__ import annotations

import hashlib
import re
import unicodedata

# All 59 Spanish NUTS3 codes -> 2-digit INE province code
NUTS3_TO_PROVINCE: dict[str, str] = {
    "ES111": "15",  # A Coruña
    "ES112": "27",  # Lugo
    "ES113": "32",  # Ourense
    "ES114": "36",  # Pontevedra
    "ES120": "33",  # Asturias
    "ES130": "39",  # Cantabria
    "ES211": "01",  # Araba/Álava
    "ES212": "20",  # Gipuzkoa
    "ES213": "48",  # Bizkaia
    "ES220": "31",  # Navarra
    "ES230": "26",  # La Rioja
    "ES241": "22",  # Huesca
    "ES242": "44",  # Teruel
    "ES243": "50",  # Zaragoza
    "ES300": "28",  # Madrid
    "ES411": "05",  # Ávila
    "ES412": "09",  # Burgos
    "ES413": "24",  # León
    "ES414": "34",  # Palencia
    "ES415": "37",  # Salamanca
    "ES416": "40",  # Segovia
    "ES417": "42",  # Soria
    "ES418": "47",  # Valladolid
    "ES419": "49",  # Zamora
    "ES421": "02",  # Albacete
    "ES422": "13",  # Ciudad Real
    "ES423": "16",  # Cuenca
    "ES424": "19",  # Guadalajara
    "ES425": "45",  # Toledo
    "ES431": "06",  # Badajoz
    "ES432": "10",  # Cáceres
    "ES511": "08",  # Barcelona
    "ES512": "17",  # Girona
    "ES513": "25",  # Lleida
    "ES514": "43",  # Tarragona
    "ES521": "03",  # Alicante/Alacant
    "ES522": "12",  # Castellón/Castelló
    "ES523": "46",  # Valencia/València
    "ES531": "07",  # Eivissa y Formentera
    "ES532": "07",  # Mallorca
    "ES533": "07",  # Menorca
    "ES611": "04",  # Almería
    "ES612": "11",  # Cádiz
    "ES613": "14",  # Córdoba
    "ES614": "18",  # Granada
    "ES615": "21",  # Huelva
    "ES616": "23",  # Jaén
    "ES617": "29",  # Málaga
    "ES618": "41",  # Sevilla
    "ES620": "30",  # Murcia
    "ES630": "51",  # Ceuta
    "ES640": "52",  # Melilla
    "ES703": "38",  # El Hierro
    "ES704": "35",  # Fuerteventura
    "ES705": "35",  # Gran Canaria
    "ES706": "38",  # La Gomera
    "ES707": "38",  # La Palma
    "ES708": "35",  # Lanzarote
    "ES709": "38",  # Tenerife
}

NUTS2_TO_CCAA: dict[str, str] = {
    "ES11": "12",  # Galicia
    "ES12": "03",  # Asturias
    "ES13": "06",  # Cantabria
    "ES21": "16",  # País Vasco
    "ES22": "15",  # Navarra
    "ES23": "17",  # La Rioja
    "ES24": "02",  # Aragón
    "ES30": "13",  # Madrid
    "ES41": "07",  # Castilla y León
    "ES42": "08",  # Castilla-La Mancha
    "ES43": "11",  # Extremadura
    "ES51": "09",  # Cataluña
    "ES52": "10",  # Comunitat Valenciana
    "ES53": "04",  # Illes Balears
    "ES61": "01",  # Andalucía
    "ES62": "14",  # Murcia
    "ES63": "18",  # Ceuta
    "ES64": "19",  # Melilla
    "ES70": "05",  # Canarias
}

PROVINCE_TO_CCAA: dict[str, str] = {
    "01": "16", "02": "08", "03": "10", "04": "01", "05": "07",
    "06": "11", "07": "04", "08": "09", "09": "07", "10": "11",
    "11": "01", "12": "10", "13": "08", "14": "01", "15": "12",
    "16": "08", "17": "09", "18": "01", "19": "08", "20": "16",
    "21": "01", "22": "02", "23": "01", "24": "07", "25": "09",
    "26": "17", "27": "12", "28": "13", "29": "01", "30": "14",
    "31": "15", "32": "12", "33": "03", "34": "07", "35": "05",
    "36": "12", "37": "07", "38": "05", "39": "06", "40": "07",
    "41": "01", "42": "07", "43": "09", "44": "02", "45": "08",
    "46": "10", "47": "07", "48": "16", "49": "07", "50": "02",
    "51": "18", "52": "19",
}

_NIF_RE = re.compile(r"^[A-Z0-9]\d{7}[A-Z0-9]$")
_DNI_RE = re.compile(r"^\d{8}[A-Z]$")
_NIE_RE = re.compile(r"^[XYZ]\d{7}[A-Z]$")
_CIF_RE = re.compile(r"^[ABCDEFGHJNPQRSUVW]\d{7}[0-9A-J]$")
_SPECIAL_NIF_RE = re.compile(r"^[KLM]\d{7}[A-Z0-9]$")
_DIR3_RE = re.compile(r"^(?:[A-Z]\d{8}|[A-Z]{2}\d{7}|[ELUAI][A-Z0-9]\d{7})$")

_DNI_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
_CIF_LETTERS = "JABCDEFGHI"

_PUNCT_RE = re.compile(r"[.,;:/\\\-_()\[\]{}\"'«»·`´]+")
_SPACE_RE = re.compile(r"\s+")

_LEGAL_FORM_SUFFIXES: tuple[str, ...] = (
    "SOCIEDAD ANONIMA UNIPERSONAL",
    "SOCIEDAD LIMITADA UNIPERSONAL",
    "SOCIEDAD LIMITADA LABORAL",
    "SOCIEDAD LIMITADA PROFESIONAL",
    "SOCIEDAD LIMITADA NUEVA EMPRESA",
    "SOCIEDAD ANONIMA LABORAL",
    "SOCIEDAD COOPERATIVA",
    "SOCIEDAD LIMITADA",
    "SOCIEDAD ANONIMA",
    "SOCIEDAD CIVIL",
    "UNION TEMPORAL DE EMPRESAS",
    "AGRUPACION DE INTERES ECONOMICO",
    "COMUNIDAD DE BIENES",
    "S A U",
    "S L U",
    "S L L",
    "S L P",
    "S L N E",
    "S A L",
    "S COOP",
    "S L",
    "S A",
    "S C",
    "SAU",
    "SLU",
    "SLL",
    "SLP",
    "SLNE",
    "SAL",
    "SCOOP",
    "UTE",
    "AIE",
    "SL",
    "SA",
    "CB",
    "SC",
)


def strip_accents(text: str) -> str:
    """Fold Unicode accents/diacritics to ASCII base characters."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def is_masked_nif(value: str | None) -> bool:
    """Detect anonymized/masked personal identifiers like '***0456**' or 'Benef. no publicable'."""
    if not value:
        return False
    s = strip_accents(value).strip().upper()
    if (
        "*" in s
        or "ANON" in s
        or "PROTEG" in s
        or "NO PUBLICABLE" in s
        or "NO_PUBLICABLE" in s
        or "CONFIDENCIAL" in s
        or "RESERVADO" in s
        or s in {"XXX", "XXXX"}
    ):
        return True
    if re.fullmatch(r"X{2,}\d+X*", s):
        return True
    return False


def normalize_nif(value: str | None) -> str | None:
    """
    Normalize Spanish NIF/DNI/NIE/CIF strings (uppercase, stripped punctuation & ES prefix).
    Returns None for empty, masked, or malformed values.
    """
    if not value or is_masked_nif(value):
        return None
    cleaned = re.sub(r"[\s.\-_/]+", "", value.strip().upper())
    if cleaned.startswith("ES") and len(cleaned) == 11 and _NIF_RE.match(cleaned[2:]):
        cleaned = cleaned[2:]
    # Pad 7-digit DNI with leading zero if valid 7d+letter
    if re.fullmatch(r"\d{7}[A-Z]", cleaned):
        cleaned = "0" + cleaned
    if not _NIF_RE.match(cleaned):
        return None
    # Reject all-zero digit bodies like 00000000T
    if cleaned[1:8] == "0000000" and cleaned[0] in "0XYZ":
        return None
    return cleaned


def verify_nif_check_digit(nif: str) -> bool:
    """Validate the control character of a normalized Spanish DNI, NIE, or CIF."""
    if _DNI_RE.match(nif):
        return _DNI_LETTERS[int(nif[:8]) % 23] == nif[8]
    if _NIE_RE.match(nif):
        prefix = {"X": "0", "Y": "1", "Z": "2"}[nif[0]]
        return _DNI_LETTERS[int(prefix + nif[1:8]) % 23] == nif[8]
    if _CIF_RE.match(nif):
        digits = nif[1:8]
        even_sum = sum(int(digits[i]) for i in (1, 3, 5))
        odd_sum = 0
        for i in (0, 2, 4, 6):
            doubled = int(digits[i]) * 2
            odd_sum += (doubled // 10) + (doubled % 10)
        ctrl_digit = (10 - ((even_sum + odd_sum) % 10)) % 10
        ctrl_letter = _CIF_LETTERS[ctrl_digit]
        first = nif[0]
        last = nif[8]
        if first in "KPQRSNW":
            return last == ctrl_letter
        if first in "ABEH":
            return last == str(ctrl_digit)
        return last in (str(ctrl_digit), ctrl_letter)
    return False


def is_valid_nif(value: str | None, *, check_digit: bool = False) -> bool:
    """Return True if value normalizes to a valid Spanish NIF/DNI/NIE/CIF format."""
    norm = normalize_nif(value)
    if norm is None:
        return False
    if not (_DNI_RE.match(norm) or _NIE_RE.match(norm) or _CIF_RE.match(norm) or _SPECIAL_NIF_RE.match(norm)):
        return False
    if check_digit and not _SPECIAL_NIF_RE.match(norm):
        return verify_nif_check_digit(norm)
    return True


def normalize_dir3(value: str | None) -> str | None:
    """Normalize and validate a 9-character Spanish DIR3 organism code."""
    if not value:
        return None
    cleaned = re.sub(r"[\s\-_]+", "", value.strip().upper())
    if len(cleaned) != 9 or not _DIR3_RE.match(cleaned):
        return None
    return cleaned


def is_valid_dir3(value: str | None) -> bool:
    """Return True if value is a valid 9-character DIR3 code."""
    return normalize_dir3(value) is not None


def infer_admin_level_from_dir3(dir3: str | None) -> str | None:
    """Infer administration level from a DIR3 prefix."""
    norm = normalize_dir3(dir3)
    if not norm:
        return None
    head = norm[0]
    if head == "E":
        return "age"
    if head == "A":
        return "ccaa"
    if head == "L":
        return "local"
    if head == "U":
        return "universidad"
    if head in ("I", "G"):
        return "institucional"
    return None


def nuts_to_province(nuts_code: str | None) -> str | None:
    """Map a Spanish NUTS3 code (e.g. 'ES300', 'ES511') to 2-digit INE province code."""
    if not nuts_code:
        return None
    code = nuts_code.strip().upper()
    return NUTS3_TO_PROVINCE.get(code)


def nuts_to_ccaa(nuts_code: str | None) -> str | None:
    """Map a Spanish NUTS2 or NUTS3 code to 2-digit INE CCAA code ('01'..'19')."""
    if not nuts_code:
        return None
    code = nuts_code.strip().upper()
    if code[:4] in NUTS2_TO_CCAA:
        return NUTS2_TO_CCAA[code[:4]]
    prov = NUTS3_TO_PROVINCE.get(code)
    if prov:
        return PROVINCE_TO_CCAA.get(prov)
    return None


def province_to_ccaa(province_code: str | None) -> str | None:
    """Map a 2-digit INE province code to its 2-digit CCAA code."""
    if not province_code:
        return None
    return PROVINCE_TO_CCAA.get(province_code.strip().zfill(2))


def normalize_name(name: str | None) -> str:
    """NFKD accent-folded, uppercase, punctuation-collapsed canonical name."""
    if not name:
        return ""
    folded = strip_accents(name).upper()
    cleaned = _PUNCT_RE.sub(" ", folded)
    return _SPACE_RE.sub(" ", cleaned).strip()


def normalize_company_name(name: str | None) -> str:
    """Normalize a Spanish company name and strip trailing corporate legal-form suffixes."""
    norm = normalize_name(name)
    if not norm:
        return ""
    changed = True
    while changed and norm:
        changed = False
        for suffix in _LEGAL_FORM_SUFFIXES:
            if norm == suffix:
                break
            if norm.endswith(" " + suffix):
                norm = norm[: -(len(suffix) + 1)].strip()
                changed = True
                break
    return norm


def normalize_person_name(name: str | None) -> str:
    """
    Canonicalize Spanish personal names, flipping 'APELLIDO1 APELLIDO2, NOMBRE'
    to 'NOMBRE APELLIDO1 APELLIDO2' with accent folding and uppercase tokens.
    """
    if not name:
        return ""
    raw = name.strip()
    if "," in raw:
        left, right = raw.split(",", 1)
        left_clean = left.strip()
        right_clean = right.strip()
        if left_clean and right_clean:
            raw = f"{right_clean} {left_clean}"
    return normalize_name(raw)


def normalize_address(address: str | None) -> str:
    """Normalize a Spanish postal address for clustering/matching."""
    norm = normalize_name(address)
    if not norm:
        return ""
    replacements = {
        "CL ": "CALLE ",
        "C ": "CALLE ",
        "AVDA ": "AVENIDA ",
        "AV ": "AVENIDA ",
        "PZA ": "PLAZA ",
        "PL ": "PLAZA ",
        "PSO ": "PASEO ",
        "CTRA ": "CARRETERA ",
        "POL ": "POLIGONO ",
        "URB ": "URBANIZACION ",
        "NUM ": "NUMERO ",
        "N ": "NUMERO ",
    }
    padded = norm + " "
    for short, full in replacements.items():
        if padded.startswith(short):
            padded = full + padded[len(short):]
            break
    return _SPACE_RE.sub(" ", padded).strip()


def borme_2024_hash(name: str) -> str:
    """
    Compute the BquantFinance/licitaciones-espana BORME person pseudonymization hash:
    sha256(f"borme_2024:{name.strip().upper()}")[:16].
    """
    payload = f"borme_2024:{name.strip().upper()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def sha1_12(text: str) -> str:
    """Deterministic 12-char SHA-1 hex digest."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def sha1_8(text: str) -> str:
    """Deterministic 8-char SHA-1 hex digest."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def make_organism_id(
    dir3: str | None = None,
    nif: str | None = None,
    name: str | None = None,
) -> str:
    """Generate deterministic organism ID: org:dir3:<DIR3> | org:nif:<NIF> | org:norm:<sha1_12>."""
    d = normalize_dir3(dir3)
    if d:
        return f"org:dir3:{d}"
    n = normalize_nif(nif)
    if n:
        return f"org:nif:{n}"
    nm = normalize_name(name)
    if nm:
        return f"org:norm:{sha1_12(nm)}"
    raise ValueError("Cannot derive organism ID without dir3, nif, or name")


def make_company_id(
    nif: str | None = None,
    province_code: str | None = None,
    hoja: str | None = None,
    name: str | None = None,
) -> str:
    """Generate deterministic company ID: comp:nif:<NIF> | comp:borme:<prov>:<hoja> | comp:norm:<sha1_12>."""
    n = normalize_nif(nif)
    if n:
        return f"comp:nif:{n}"
    if province_code and hoja:
        prov = province_code.strip().zfill(2)
        h = re.sub(r"\s+", "", str(hoja).strip().upper())
        if h:
            return f"comp:borme:{prov}:{h}"
    nm = normalize_company_name(name) or normalize_name(name)
    if nm:
        return f"comp:norm:{sha1_12(nm)}"
    raise ValueError("Cannot derive company ID without nif, (province_code, hoja), or name")


def make_person_id(
    name: str | None = None,
    borme_hash: str | None = None,
) -> str:
    """Generate deterministic person ID: pers:norm:<sha1_12> | pers:hash:<borme_persona_hash>."""
    nm = normalize_person_name(name)
    if nm:
        return f"pers:norm:{sha1_12(nm)}"
    if borme_hash and borme_hash.strip():
        return f"pers:hash:{borme_hash.strip().lower()}"
    raise ValueError("Cannot derive person ID without name or borme_hash")
