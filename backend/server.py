from fastapi import FastAPI, APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import PyMongoError
import httpx
import os
import io
import csv
import logging
from pathlib import Path
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import List, Optional, Literal
import uuid
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, date, timezone, timedelta
from collections import defaultdict
import calendar as cal_mod
import unicodedata
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

from leave_balance import calculate_leave_balance, merge_date_ranges
from transport_rates import (
    TRANSPORT_RATES,
    TRANSPORT_RATES_BY_NAME,
    calculate_transport_prices,
    normalize_town_name,
)

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

@asynccontextmanager
async def lifespan(_: FastAPI):
    await ensure_seed()
    await db.sessions.delete_many({"expires_at": {"$lte": now_iso()}})
    if not PIN_PEPPER:
        logging.warning("PIN_PEPPER non configurato: impostalo prima della pubblicazione")
    yield
    client.close()


app = FastAPI(title="LAPS Turni API", version="1.8.1", lifespan=lifespan)
api_router = APIRouter(prefix="/api")

ROLE_AUTISTA = "Autista"
ROLE_CAPOTURNO = "Capoturno"
ROLE_SOCCORRITORE = "Soccorritore"
ROLE_VOLONTARIO = "Volontario"

SHIFT_MATTINA = "Mattina"
SHIFT_POMERIGGIO = "Pomeriggio"
SHIFT_TRASPORTI = "Trasporti"
SHIFT_NOTTE = "Notte"

SHIFT_TYPES = [SHIFT_MATTINA, SHIFT_POMERIGGIO, SHIFT_TRASPORTI, SHIFT_NOTTE]
# Il generatore automatico storico continua a creare i tre turni di presidio.
# Trasporti viene gestito manualmente o tramite l'importazione mensile.
GENERATED_SHIFT_TYPES = [SHIFT_MATTINA, SHIFT_POMERIGGIO, SHIFT_NOTTE]
ITALY_TZ = ZoneInfo("Europe/Rome")
SESSION_DAYS = 365
PIN_HASH_ITERATIONS = 210_000
PIN_PEPPER = os.getenv("PIN_PEPPER", "")
PIN_BOOTSTRAP_KEY = os.getenv("PIN_BOOTSTRAP_KEY", "")
NOMINATIM_BASE_URL = os.getenv("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org").rstrip("/")
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org").rstrip("/")
GEOCODING_USER_AGENT = os.getenv(
    "GEOCODING_USER_AGENT",
    "LAPS-Turni/1.8.1 (tariffario trasporti)",
)
TRANSPORT_ORIGIN_LAT = float(os.getenv("TRANSPORT_ORIGIN_LAT", "39.9283"))
TRANSPORT_ORIGIN_LON = float(os.getenv("TRANSPORT_ORIGIN_LON", "8.5320"))

MONTH_NAMES_IT = {
    1: "gennaio",
    2: "febbraio",
    3: "marzo",
    4: "aprile",
    5: "maggio",
    6: "giugno",
    7: "luglio",
    8: "agosto",
    9: "settembre",
    10: "ottobre",
    11: "novembre",
    12: "dicembre",
}

# Italian national holidays (month, day) - fixed dates
FIXED_HOLIDAYS = {
    (1, 1): "Capodanno",
    (1, 6): "Epifania",
    (4, 25): "Festa della Liberazione",
    (5, 1): "Festa dei Lavoratori",
    (6, 2): "Festa della Repubblica",
    (8, 15): "Ferragosto",
    (11, 1): "Ognissanti",
    (12, 8): "Immacolata",
    (12, 25): "Natale",
    (12, 26): "Santo Stefano",
}

SEED_USERS_DEMO = [  # Mantenuti come riferimento, NON più auto-seedati
    {"name": "Marco Rossi", "role": ROLE_AUTISTA},
]


# ============ MODELS ============
OperationalRole = Literal["Autista", "Capoturno", "Soccorritore"]


class User(BaseModel):
    id: str
    name: str
    role: str
    is_admin: bool = False
    secondary_roles: List[OperationalRole] = Field(default_factory=list)


class Shift(BaseModel):
    id: str
    date: str  # YYYY-MM-DD
    shift_type: str  # Mattina/Pomeriggio/Trasporti/Notte
    user_id: str
    user_name: str
    role: str
    created_at: str


class VolunteerAttendance(BaseModel):
    id: str
    date: str
    shift_type: str
    user_id: str
    user_name: str
    created_at: str


class VolunteerAttendanceCreate(BaseModel):
    date: str
    shift_type: Literal["Mattina", "Pomeriggio", "Trasporti", "Notte"]
    user_id: Optional[str] = None

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        return validate_iso_date(value)


class ShiftCreate(BaseModel):
    date: str
    shift_type: Literal["Mattina", "Pomeriggio", "Trasporti", "Notte"]
    user_id: str
    role: Optional[OperationalRole] = None
    confirm_secondary_roles: bool = False

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        return validate_iso_date(value)


class ShiftTeamUpsert(BaseModel):
    date: str
    shift_type: Literal["Mattina", "Pomeriggio", "Trasporti", "Notte"]
    user_ids: List[str] = Field(min_length=3, max_length=3)
    # Legacy clients send unordered IDs; new clients specify the role of each ID.
    roles: Optional[List[OperationalRole]] = Field(default=None, min_length=3, max_length=3)
    confirm_secondary_roles: bool = False
    # Only the manual team endpoint may honor these individual confirmations.
    confirm_recovery_user_ids: List[str] = Field(default_factory=list, max_length=3)

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        return validate_iso_date(value)

    @field_validator("user_ids")
    @classmethod
    def validate_unique_members(cls, value: List[str]) -> List[str]:
        if len(set(value)) != 3:
            raise ValueError("Seleziona tre persone diverse")
        return value


class ShiftImportAbsence(BaseModel):
    user_id: str
    start_date: str
    end_date: str
    absence_type: Literal["Malattia", "Ferie"] = "Malattia"

    @field_validator("start_date", "end_date")
    @classmethod
    def validate_dates(cls, value: str) -> str:
        return validate_iso_date(value)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_date > self.end_date:
            raise ValueError("La data di inizio deve precedere o coincidere con quella di fine")
        return self


class ShiftImportRequest(BaseModel):
    teams: List[ShiftTeamUpsert] = Field(default_factory=list, max_length=500)
    absences: List[ShiftImportAbsence] = Field(default_factory=list, max_length=200)
    replace_month: bool = False
    replace_imported_vacations: bool = False
    confirm_secondary_roles: bool = False

    @model_validator(mode="after")
    def validate_content(self):
        if not self.teams and not self.absences:
            raise ValueError("L'importazione non contiene turni o assenze")
        if self.replace_month and not self.teams:
            raise ValueError("Un file di sole assenze non può sostituire i turni del mese")
        if self.replace_imported_vacations and not self.replace_month:
            raise ValueError("Per sostituire le ferie importate attiva la sostituzione del mese")
        return self


class SwapRequest(BaseModel):
    id: str
    from_user_id: str
    from_user_name: str
    to_user_id: str
    to_user_name: str
    shift_id: str
    shift_date: str
    shift_type: str
    shift_role: Optional[OperationalRole] = None
    return_shift_id: Optional[str] = None
    return_shift_date: Optional[str] = None
    return_shift_type: Optional[str] = None
    return_shift_role: Optional[OperationalRole] = None
    status: str  # pending/accepted/rejected/cancelled
    created_at: str
    message: Optional[str] = None


class SwapCreate(BaseModel):
    from_user_id: str
    to_user_id: str
    shift_id: str
    return_shift_id: Optional[str] = None
    confirm_secondary_roles: bool = False
    message: Optional[str] = None


class LeaveRequest(BaseModel):
    id: str
    user_id: str
    user_name: str
    start_date: str
    end_date: str
    absence_type: Literal["Ferie", "Permesso", "Malattia"] = "Ferie"
    reason: Optional[str] = None
    status: str  # pending/approved/rejected/cancelled
    created_at: str


class LeaveCreate(BaseModel):
    user_id: str
    start_date: str
    end_date: str
    absence_type: Literal["Ferie", "Permesso", "Malattia"] = "Ferie"
    reason: Optional[str] = None

    @field_validator("start_date", "end_date")
    @classmethod
    def validate_dates(cls, value: str) -> str:
        return validate_iso_date(value)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_date > self.end_date:
            raise ValueError("La data di inizio deve precedere o coincidere con quella di fine")
        return self


class CalendarAbsence(BaseModel):
    id: str
    user_id: str
    user_name: str
    start_date: str
    end_date: str
    absence_type: Literal["Malattia"]


class Notification(BaseModel):
    id: str
    user_id: str
    title: str
    body: str
    type: str  # shift/swap/leave
    read: bool = False
    created_at: str


class GenerateRequest(BaseModel):
    year: int = Field(ge=2020, le=2100)
    month: int = Field(ge=1, le=12)
    overwrite: bool = False


class UserCreate(BaseModel):
    name: str
    role: str
    pin: str
    secondary_roles: List[OperationalRole] = Field(default_factory=list, max_length=2)

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        return normalize_pin(value)


class UserUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    secondary_roles: Optional[List[OperationalRole]] = Field(default=None, max_length=2)


class LeaveBalanceUpdate(BaseModel):
    initial_balance: float = Field(ge=-365, le=1000)
    balance_date: str

    @field_validator("balance_date")
    @classmethod
    def validate_balance_date(cls, value: str) -> str:
        try:
            parsed = date.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("La data deve essere nel formato AAAA-MM-GG") from exc
        if parsed.isoformat() != value:
            raise ValueError("La data deve essere nel formato AAAA-MM-GG")
        return value


class SetupMember(BaseModel):
    name: str
    role: str
    pin: str

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        return normalize_pin(value)


class SetupPayload(BaseModel):
    members: List[SetupMember]
    # admin_index resta accettato per compatibilita con le installazioni precedenti.
    admin_index: Optional[int] = None
    admin_indices: Optional[List[int]] = None


class LoginPayload(BaseModel):
    user_id: str
    pin: str

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        return normalize_pin(value)


class ChangePinPayload(BaseModel):
    current_pin: str
    new_pin: str

    @field_validator("current_pin", "new_pin")
    @classmethod
    def validate_pins(cls, value: str) -> str:
        return normalize_pin(value)


class ResetPinPayload(BaseModel):
    new_pin: str

    @field_validator("new_pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        return normalize_pin(value)


class BootstrapPinMember(BaseModel):
    user_id: str
    pin: str

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        return normalize_pin(value)


class BootstrapPinsPayload(BaseModel):
    bootstrap_key: str
    members: List[BootstrapPinMember]


# ============ HELPERS ============
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def today_italy() -> date:
    return datetime.now(ITALY_TZ).date()


def normalize_pin(value: str) -> str:
    if not isinstance(value, str) or not value.isdigit() or not 4 <= len(value) <= 6:
        raise ValueError("Il PIN deve contenere da 4 a 6 cifre")
    return value


def ensure_pin_security_configured():
    if not PIN_PEPPER:
        raise HTTPException(503, "Configura PIN_PEPPER sul server prima di usare i PIN")


def hash_pin(pin: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        f"{pin}{PIN_PEPPER}".encode("utf-8"),
        salt,
        PIN_HASH_ITERATIONS,
    )
    return "pbkdf2_sha256${}${}${}".format(
        PIN_HASH_ITERATIONS,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_pin(pin: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_encoded, expected_encoded = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_encoded.encode("ascii"))
        expected = base64.urlsafe_b64decode(expected_encoded.encode("ascii"))
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            f"{pin}{PIN_PEPPER}".encode("utf-8"),
            salt,
            int(iterations),
        )
        return hmac.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


def public_user(user: dict) -> dict:
    return {
        **{key: user[key] for key in ("id", "name", "role", "is_admin")},
        "secondary_roles": effective_secondary_roles(user),
    }


async def create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    session = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(days=SESSION_DAYS)).isoformat(),
    }
    await db.sessions.insert_one(session)
    return token


def unauthorized(message: str = "Accesso richiesto") -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=message,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(authorization: Optional[str] = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise unauthorized()
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise unauthorized()
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    session = await db.sessions.find_one({"token_hash": token_hash}, {"_id": 0})
    if not session:
        raise unauthorized("Sessione non valida. Accedi di nuovo")
    if session["expires_at"] <= now_iso():
        await db.sessions.delete_one({"token_hash": token_hash})
        raise unauthorized("Sessione scaduta. Accedi di nuovo")
    user = await db.users.find_one({"id": session["user_id"]}, {"_id": 0})
    if not user:
        await db.sessions.delete_one({"token_hash": token_hash})
        raise unauthorized("Utente non disponibile")
    return user


async def require_admin(current_user: dict = Depends(get_current_user)) -> dict:
    if not current_user.get("is_admin"):
        raise HTTPException(403, "Operazione riservata all'amministratore")
    return current_user


def ensure_self_or_admin(current_user: dict, user_id: str):
    if current_user["id"] != user_id and not current_user.get("is_admin"):
        raise HTTPException(403, "Non puoi accedere ai dati di un altro utente")


async def check_login_throttle(user_id: str):
    attempt = await db.login_attempts.find_one({"user_id": user_id}, {"_id": 0})
    if attempt and attempt.get("blocked_until", "") > now_iso():
        raise HTTPException(429, "Troppi tentativi. Riprova tra 15 minuti")


async def record_failed_login(user_id: str):
    now = datetime.now(timezone.utc)
    attempt = await db.login_attempts.find_one({"user_id": user_id}, {"_id": 0})
    window_start = now - timedelta(minutes=15)
    if not attempt or attempt.get("window_started", "") < window_start.isoformat():
        count = 1
        started = now.isoformat()
    else:
        count = int(attempt.get("count", 0)) + 1
        started = attempt["window_started"]
    updates = {"count": count, "window_started": started, "blocked_until": ""}
    if count >= 5:
        updates["blocked_until"] = (now + timedelta(minutes=15)).isoformat()
    await db.login_attempts.update_one(
        {"user_id": user_id},
        {"$set": updates},
        upsert=True,
    )


def validate_iso_date(value: str) -> str:
    """Validate and normalize an ISO calendar date (YYYY-MM-DD)."""
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("La data deve essere nel formato AAAA-MM-GG") from exc
    normalized = parsed.isoformat()
    if normalized != value:
        raise ValueError("La data deve essere nel formato AAAA-MM-GG")
    return normalized


def format_iso_date_it(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    return parsed.strftime("%d/%m/%Y")


def validate_month_string(value: str) -> str:
    try:
        parsed = datetime.strptime(value, "%Y-%m")
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Il mese deve essere nel formato AAAA-MM") from exc
    normalized = parsed.strftime("%Y-%m")
    if normalized != value:
        raise HTTPException(400, "Il mese deve essere nel formato AAAA-MM")
    return normalized


def is_holiday(d: date) -> Optional[str]:
    return FIXED_HOLIDAYS.get((d.month, d.day))


def clean_doc(doc: dict) -> dict:
    if doc and "_id" in doc:
        doc.pop("_id", None)
    return doc


async def ensure_seed():
    # No auto-seed: setup must be done via /api/setup
    logging.info("Startup OK - setup endpoint available at POST /api/setup")


async def create_notifications(
    user_ids: list[str],
    title: str,
    body: str,
    n_type: str,
):
    unique_user_ids = list(dict.fromkeys(user_ids))
    if not unique_user_ids:
        return
    created_at = now_iso()
    notifications = [
        {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "title": title,
            "body": body,
            "type": n_type,
            "read": False,
            "created_at": created_at,
        }
        for user_id in unique_user_ids
    ]
    await db.notifications.insert_many([item.copy() for item in notifications])


async def create_notification(
    user_id: str,
    title: str,
    body: str,
    n_type: str,
):
    await create_notifications([user_id], title, body, n_type)


async def estimate_road_distance_from_cabras(town: str) -> dict:
    """Geocode a Sardinian town and return driving distance, with Mongo caching."""
    query_key = normalize_town_name(town)
    cached = await db.transport_estimates.find_one({"query_key": query_key}, {"_id": 0})
    if cached:
        return cached

    headers = {
        "User-Agent": GEOCODING_USER_AGENT,
        "Accept-Language": "it",
    }
    geocode_params = {
        "q": f"{town}, Sardegna, Italia",
        "format": "jsonv2",
        "countrycodes": "it",
        "limit": 5,
        "addressdetails": 1,
    }
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as http:
            geocode_response = await http.get(
                f"{NOMINATIM_BASE_URL}/search",
                params=geocode_params,
            )
            geocode_response.raise_for_status()
            candidates = geocode_response.json()
            if not candidates:
                raise HTTPException(404, "Località non trovata. Prova a specificare anche la provincia")
            destination = next(
                (
                    item for item in candidates
                    if "sardegna" in item.get("display_name", "").casefold()
                ),
                candidates[0],
            )
            destination_lat = float(destination["lat"])
            destination_lon = float(destination["lon"])
            route_response = await http.get(
                (
                    f"{OSRM_BASE_URL}/route/v1/driving/"
                    f"{TRANSPORT_ORIGIN_LON},{TRANSPORT_ORIGIN_LAT};"
                    f"{destination_lon},{destination_lat}"
                ),
                params={"overview": "false", "steps": "false"},
            )
            route_response.raise_for_status()
            route_payload = route_response.json()
    except HTTPException:
        raise
    except (httpx.HTTPError, TypeError, ValueError, KeyError) as exc:
        logging.warning("Stima trasporto non disponibile per %s: %s", town, exc)
        raise HTTPException(
            503,
            "Calcolo automatico temporaneamente non disponibile. Inserisci i chilometri manualmente",
        ) from exc

    if route_payload.get("code") != "Ok" or not route_payload.get("routes"):
        raise HTTPException(
            404,
            "Non è stato possibile calcolare un percorso stradale. Inserisci i chilometri manualmente",
        )
    distance_meters = route_payload["routes"][0].get("distance")
    if not isinstance(distance_meters, (int, float)):
        raise HTTPException(503, "Il servizio cartografico non ha restituito una distanza valida")
    road_km = int(distance_meters / 1000 + 0.5)
    result = {
        "query_key": query_key,
        "requested_town": town.strip(),
        "display_name": destination.get("display_name", town.strip()),
        "latitude": destination_lat,
        "longitude": destination_lon,
        "km": road_km,
        "created_at": now_iso(),
    }
    await db.transport_estimates.update_one(
        {"query_key": query_key},
        {"$set": result},
        upsert=True,
    )
    return result


async def ensure_unique_user_name(name: str, exclude_user_id: Optional[str] = None):
    users = await db.users.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(200)
    normalized = name.strip().casefold()
    if any(
        user.get("id") != exclude_user_id
        and user.get("name", "").strip().casefold() == normalized
        for user in users
    ):
        raise HTTPException(409, "Esiste già un utente con questo nome")


async def validate_shift_assignment(
    *,
    date_str: str,
    shift_type: str,
    user: dict,
    role: Optional[str] = None,
    exclude_shift_id: Optional[str] = None,
    exclude_shift_ids: Optional[List[str]] = None,
    session=None,
    manual_afternoon_recovery: bool = False,
    recovery_confirmed: bool = False,
):
    """Reject assignments that break the one-person-per-group roster rules."""
    if user.get("role") not in OPERATIONAL_ROLES:
        raise HTTPException(400, "I volontari si aggiungono dal calendario come presenza extra")
    role = role or user["role"]
    ignored_ids = list(dict.fromkeys([
        *(exclude_shift_ids or []),
        *([exclude_shift_id] if exclude_shift_id else []),
    ]))

    def ignore_current(query: dict):
        if ignored_ids:
            query["id"] = {"$nin": ignored_ids}

    occupied_role_query = {
        "date": date_str,
        "shift_type": shift_type,
        "role": role,
    }
    ignore_current(occupied_role_query)
    if await db.shifts.find_one(occupied_role_query, {"_id": 0}, session=session):
        raise HTTPException(
            409,
            f"Il gruppo {role} è già assegnato al turno {shift_type} del {format_iso_date_it(date_str)}",
        )
    same_user_query = {"date": date_str, "shift_type": shift_type, "user_id": user["id"]}
    ignore_current(same_user_query)
    if await db.shifts.find_one(same_user_query, {"_id": 0}, session=session):
        raise HTTPException(409, f"{user['name']} è già in questa squadra con un altro ruolo")

    leave = await db.leaves.find_one(
        {
            "user_id": user["id"],
            "status": "approved",
            "start_date": {"$lte": date_str},
            "end_date": {"$gte": date_str},
        },
        {"_id": 0},
        session=session,
    )
    if leave:
        raise HTTPException(409, f"{user['name']} è in ferie il {format_iso_date_it(date_str)}")

    assigned_date = date.fromisoformat(date_str)
    previous_dates = [(assigned_date - timedelta(days=1)).isoformat()]
    previous_night_query = {
        "user_id": user["id"],
        "shift_type": SHIFT_NOTTE,
        "date": {"$in": previous_dates},
    }
    ignore_current(previous_night_query)
    if await db.shifts.find_one(previous_night_query, {"_id": 0}, session=session):
        message = f"{user['name']} è in smontante/riposo il {format_iso_date_it(date_str)}"
        if not manual_afternoon_recovery or shift_type != SHIFT_POMERIGGIO:
            raise HTTPException(409, message)
        # Trasporti overlaps the afternoon shift (08:00–16:00 / 14:00–20:00).
        transport_query = {"date": date_str, "shift_type": SHIFT_TRASPORTI, "user_id": user["id"]}
        ignore_current(transport_query)
        if await db.shifts.find_one(transport_query, {"_id": 0}, session=session):
            raise HTTPException(409, f"{user['name']} ha già il turno Trasporti il {format_iso_date_it(date_str)}")
        if not recovery_confirmed:
            raise HTTPException(409, detail={
                "code": "night_recovery_confirmation_required",
                "message": message,
                "user_id": user["id"],
            })

    if shift_type == SHIFT_NOTTE:
        following_dates = [(assigned_date + timedelta(days=1)).isoformat()]
        following_shift_query = {
            "user_id": user["id"],
            "date": {"$in": following_dates},
        }
        ignore_current(following_shift_query)
        if await db.shifts.find_one(following_shift_query, {"_id": 0}, session=session):
            raise HTTPException(
                409,
                f"{user['name']} ha già un turno nel giorno successivo alla notte",
            )


# ============ ENDPOINTS ============
@api_router.get("/")
async def root():
    return {"message": "LAPS Turni API"}


# ===== SETUP =====
OPERATIONAL_ROLES = {ROLE_AUTISTA, ROLE_CAPOTURNO, ROLE_SOCCORRITORE}
VALID_ROLES = {*OPERATIONAL_ROLES, ROLE_VOLONTARIO}
IMPORT_ROLE_ORDER = (ROLE_AUTISTA, ROLE_CAPOTURNO, ROLE_SOCCORRITORE)


def import_role_person_key(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value or "")
    without_accents = "".join(
        character for character in normalized
        if unicodedata.category(character) != "Mn"
    )
    return " ".join(sorted(without_accents.casefold().split()))


LEGACY_SECONDARY_ROLES = {
    import_role_person_key("Andrea Caddeo"): {ROLE_SOCCORRITORE},
    import_role_person_key("Lucia Murtas"): {ROLE_CAPOTURNO},
}


def effective_secondary_roles(user: dict) -> list[str]:
    if user["role"] not in OPERATIONAL_ROLES:
        return []
    configured = user.get("secondary_roles")
    if configured is None:
        configured = LEGACY_SECONDARY_ROLES.get(import_role_person_key(user.get("name", "")), ())
    return [role for role in IMPORT_ROLE_ORDER if role != user["role"] and role in configured]


def allowed_shift_roles(user: dict) -> set[str]:
    if user["role"] not in OPERATIONAL_ROLES:
        return set()
    return {user["role"], *effective_secondary_roles(user)}


def validate_secondary_roles(primary: str, secondary: list[str]) -> list[str]:
    if (secondary and primary == ROLE_VOLONTARIO) or primary in secondary or len(set(secondary)) != len(secondary):
        raise HTTPException(400, "I ruoli aggiuntivi devono essere distinti e diversi da quello principale; non sono previsti per i volontari")
    return secondary


def check_assignment_role(
    user: dict, role: str, confirmed: bool, *, already_assigned: bool = False,
) -> None:
    # Saving another member of a team must not force a historical role to change.
    if already_assigned:
        return
    if role not in allowed_shift_roles(user):
        raise HTTPException(400, f"{user['name']} non è abilitato come {role}")
    if role != user["role"] and not confirmed:
        raise HTTPException(409, f"Conferma l'assegnazione di {user['name']} come {role} (ruolo principale: {user['role']})")


@api_router.get("/setup/status")
async def setup_status():
    count = await db.users.count_documents({})
    missing_pins = await db.users.count_documents({"pin_hash": {"$exists": False}})
    configured_pins = await db.users.count_documents({"pin_hash": {"$exists": True}})
    return {
        "initialized": count > 0,
        "user_count": count,
        "pin_setup_required": count > 0 and missing_pins > 0,
        "pin_setup_available": count > 0 and configured_pins == 0,
    }


@api_router.get("/auth/users", response_model=List[User], response_model_exclude={"__all__": {"secondary_roles"}})
async def public_users_for_login():
    users = await db.users.find({}, {"_id": 0, "pin_hash": 0}).sort("name", 1).to_list(200)
    return [User(**user) for user in users]


@api_router.post("/auth/login")
async def login(payload: LoginPayload):
    ensure_pin_security_configured()
    user = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not user or not user.get("pin_hash"):
        raise unauthorized("Utente o PIN non valido")
    await check_login_throttle(user["id"])
    if not verify_pin(payload.pin, user["pin_hash"]):
        await record_failed_login(user["id"])
        raise unauthorized("Utente o PIN non valido")
    await db.login_attempts.delete_one({"user_id": user["id"]})
    token = await create_session(user["id"])
    return {"token": token, "user": public_user(user), "expires_in_days": SESSION_DAYS}


@api_router.post("/auth/logout")
async def logout(
    authorization: Optional[str] = Header(default=None),
    _: dict = Depends(get_current_user),
):
    token = (authorization or "").removeprefix("Bearer ").strip()
    await db.sessions.delete_one(
        {"token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    )
    return {"ok": True}


@api_router.get("/auth/me", response_model=User)
async def auth_me(current_user: dict = Depends(get_current_user)):
    return User(**public_user(current_user))


@api_router.post("/auth/change-pin")
async def change_pin(
    payload: ChangePinPayload,
    current_user: dict = Depends(get_current_user),
):
    ensure_pin_security_configured()
    if not verify_pin(payload.current_pin, current_user.get("pin_hash", "")):
        raise HTTPException(400, "Il PIN attuale non è corretto")
    await db.users.update_one(
        {"id": current_user["id"]},
        {"$set": {"pin_hash": hash_pin(payload.new_pin)}},
    )
    await db.sessions.delete_many({"user_id": current_user["id"]})
    token = await create_session(current_user["id"])
    return {"ok": True, "token": token}


@api_router.post("/auth/users/{user_id}/reset-pin")
async def reset_pin(
    user_id: str,
    payload: ResetPinPayload,
    current_user: dict = Depends(require_admin),
):
    ensure_pin_security_configured()
    if user_id == current_user["id"]:
        raise HTTPException(400, "Per il tuo profilo usa Cambia PIN")
    result = await db.users.update_one(
        {"id": user_id},
        {"$set": {"pin_hash": hash_pin(payload.new_pin)}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Utente non trovato")
    await db.sessions.delete_many({"user_id": user_id})
    await db.login_attempts.delete_many({"user_id": user_id})
    return {"ok": True}


@api_router.post("/auth/bootstrap")
async def bootstrap_existing_pins(payload: BootstrapPinsPayload):
    """One-time migration for installations created before PIN authentication."""
    ensure_pin_security_configured()
    if not PIN_BOOTSTRAP_KEY:
        raise HTTPException(503, "Configura PIN_BOOTSTRAP_KEY sul server per eseguire la migrazione")
    if not hmac.compare_digest(payload.bootstrap_key, PIN_BOOTSTRAP_KEY):
        raise HTTPException(403, "Codice di migrazione non valido")
    users = await db.users.find({}, {"_id": 0}).to_list(200)
    if not users:
        raise HTTPException(400, "Completa prima la configurazione iniziale")
    if any(user.get("pin_hash") for user in users):
        raise HTTPException(409, "I PIN sono già stati configurati")
    submitted = {member.user_id: member.pin for member in payload.members}
    expected_ids = {user["id"] for user in users}
    if set(submitted) != expected_ids or len(payload.members) != len(users):
        raise HTTPException(400, "Imposta un PIN per ogni utente esistente")
    admin = next((user for user in users if user.get("is_admin")), None)
    if not admin:
        raise HTTPException(409, "Nessun amministratore configurato")
    for user in users:
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {"pin_hash": hash_pin(submitted[user["id"]])}},
        )
    token = await create_session(admin["id"])
    return {"ok": True, "token": token, "user": public_user(admin)}


@api_router.post("/setup")
async def setup_init(payload: SetupPayload):
    ensure_pin_security_configured()
    existing = await db.users.count_documents({})
    if existing > 0:
        raise HTTPException(400, "Setup già completato. Usa la gestione utenti.")
    if not payload.members:
        raise HTTPException(400, "Inserisci almeno un membro")
    selected_admin_indices = payload.admin_indices
    if selected_admin_indices is None and payload.admin_index is not None:
        selected_admin_indices = [payload.admin_index]
    selected_admin_indices = list(dict.fromkeys(selected_admin_indices or []))
    if not selected_admin_indices:
        raise HTTPException(400, "Seleziona almeno un amministratore")
    if any(index < 0 or index >= len(payload.members) for index in selected_admin_indices):
        raise HTTPException(400, "Indice admin non valido")
    selected_admins = set(selected_admin_indices)
    normalized_names = set()
    for m in payload.members:
        if m.role not in VALID_ROLES:
            raise HTTPException(400, f"Ruolo non valido: {m.role}")
        if not m.name.strip():
            raise HTTPException(400, "Il nome non può essere vuoto")
        normalized_name = m.name.strip().casefold()
        if normalized_name in normalized_names:
            raise HTTPException(409, f"Nome duplicato: {m.name.strip()}")
        normalized_names.add(normalized_name)
    docs = []
    for idx, m in enumerate(payload.members):
        docs.append({
            "id": str(uuid.uuid4()),
            "name": m.name.strip(),
            "role": m.role,
            "is_admin": idx in selected_admins,
            "pin_hash": hash_pin(m.pin),
        })
    await db.users.insert_many(docs)
    admin = docs[selected_admin_indices[0]]
    token = await create_session(admin["id"])
    return {
        "ok": True,
        "created": len(docs),
        "token": token,
        "user": public_user(admin),
    }


@api_router.post("/setup/reset")
async def setup_reset(_: dict = Depends(require_admin)):
    """Wipes ALL data (users, shifts, swaps, leaves, notifications). Irreversibile."""
    await db.users.delete_many({})
    await db.shifts.delete_many({})
    await db.volunteer_attendances.delete_many({})
    await db.swaps.delete_many({})
    await db.leaves.delete_many({})
    await db.notifications.delete_many({})
    await db.sessions.delete_many({})
    await db.login_attempts.delete_many({})
    return {"ok": True}


@api_router.get("/users", response_model=List[User])
async def list_users(_: dict = Depends(get_current_user)):
    users = await db.users.find({}, {"_id": 0, "pin_hash": 0}).to_list(100)
    return [User(**public_user(u)) for u in users]


@api_router.get("/users/{user_id}", response_model=User)
async def get_user(user_id: str, _: dict = Depends(get_current_user)):
    u = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not u:
        raise HTTPException(404, "User not found")
    return User(**public_user(u))


@api_router.post("/users", response_model=User)
async def create_user(payload: UserCreate, _: dict = Depends(require_admin)):
    ensure_pin_security_configured()
    if payload.role not in VALID_ROLES:
        raise HTTPException(400, "Ruolo non valido")
    if not payload.name.strip():
        raise HTTPException(400, "Il nome non può essere vuoto")
    await ensure_unique_user_name(payload.name)
    user = {
        "id": str(uuid.uuid4()),
        "name": payload.name.strip(),
        "role": payload.role,
        "secondary_roles": validate_secondary_roles(payload.role, payload.secondary_roles),
        "is_admin": False,  # Gestione admin tramite endpoint dedicato
        "pin_hash": hash_pin(payload.pin),
    }
    await db.users.insert_one(user.copy())
    return User(**public_user(user))


@api_router.patch("/users/{user_id}", response_model=User)
async def update_user(user_id: str, payload: UserUpdate, _: dict = Depends(require_admin)):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    updates = {}
    if payload.name is not None:
        if not payload.name.strip():
            raise HTTPException(400, "Nome vuoto")
        await ensure_unique_user_name(payload.name, exclude_user_id=user_id)
        updates["name"] = payload.name.strip()
    if payload.role is not None:
        if payload.role not in VALID_ROLES:
            raise HTTPException(400, "Ruolo non valido")
        if payload.role != user["role"]:
            future_shifts = await db.shifts.count_documents(
                {"user_id": user_id, "date": {"$gte": today_italy().isoformat()}}
            )
            future_attendances = await db.volunteer_attendances.count_documents(
                {"user_id": user_id, "date": {"$gte": today_italy().isoformat()}}
            )
            future_assignments = future_shifts + future_attendances
            if future_assignments:
                raise HTTPException(
                    409,
                    f"Rimuovi prima le {future_assignments} presenze future dell'utente",
                )
        updates["role"] = payload.role
    if payload.secondary_roles is not None:
        updates["secondary_roles"] = validate_secondary_roles(updates.get("role", user["role"]), payload.secondary_roles)
        removed = set(effective_secondary_roles(user)) - set(payload.secondary_roles)
        removed.discard(updates.get("role", user["role"]))
        if removed and await db.shifts.find_one({
            "user_id": user_id, "role": {"$in": list(removed)},
            "date": {"$gte": today_italy().isoformat()},
        }, {"_id": 0, "id": 1}):
            raise HTTPException(409, "Riassegna prima i turni futuri nei ruoli che vuoi rimuovere")
    elif updates.get("role", user["role"]) != user["role"] or ("name" in updates and "secondary_roles" not in user):
        primary = updates.get("role", user["role"])
        updates["secondary_roles"] = [
            role for role in effective_secondary_roles(user) if role != primary and primary in OPERATIONAL_ROLES
        ]
    if updates:
        await db.users.update_one({"id": user_id}, {"$set": updates})
        # Propagate name/role to denormalized fields
        if "name" in updates:
            await db.shifts.update_many({"user_id": user_id}, {"$set": {"user_name": updates["name"]}})
            await db.volunteer_attendances.update_many({"user_id": user_id}, {"$set": {"user_name": updates["name"]}})
            await db.swaps.update_many({"from_user_id": user_id}, {"$set": {"from_user_name": updates["name"]}})
            await db.swaps.update_many({"to_user_id": user_id}, {"$set": {"to_user_name": updates["name"]}})
            await db.leaves.update_many({"user_id": user_id}, {"$set": {"user_name": updates["name"]}})
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    return User(**public_user(user))


@api_router.delete("/users/{user_id}")
async def delete_user(user_id: str, _: dict = Depends(require_admin)):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    if user.get("is_admin"):
        raise HTTPException(400, "Rimuovi prima il ruolo amministratore da questo utente")
    # Delete user + future shifts + their swaps/leaves/notifications
    today = today_italy().isoformat()
    await db.users.delete_one({"id": user_id})
    await db.shifts.delete_many({"user_id": user_id, "date": {"$gte": today}})
    await db.volunteer_attendances.delete_many({"user_id": user_id, "date": {"$gte": today}})
    await db.swaps.delete_many({"$or": [{"from_user_id": user_id}, {"to_user_id": user_id}], "status": "pending"})
    await db.leaves.delete_many({"user_id": user_id, "status": "pending"})
    await db.notifications.delete_many({"user_id": user_id})
    await db.sessions.delete_many({"user_id": user_id})
    await db.login_attempts.delete_many({"user_id": user_id})
    return {"ok": True}


# ===== VOLUNTEER ATTENDANCES =====
@api_router.get("/volunteer-attendances", response_model=List[VolunteerAttendance])
async def list_volunteer_attendances(
    month: Optional[str] = None,
    user_id: Optional[str] = None,
    date_str: Optional[str] = None,
    _: dict = Depends(get_current_user),
):
    query = {}
    if month:
        month = validate_month_string(month)
        query["date"] = {"$regex": f"^{month}"}
    if user_id:
        query["user_id"] = user_id
    if date_str:
        try:
            query["date"] = validate_iso_date(date_str)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    attendances = await db.volunteer_attendances.find(query, {"_id": 0}).sort("date", 1).to_list(5000)
    return [VolunteerAttendance(**attendance) for attendance in attendances]


@api_router.post("/volunteer-attendances", response_model=VolunteerAttendance)
async def create_volunteer_attendance(
    payload: VolunteerAttendanceCreate,
    current_user: dict = Depends(get_current_user),
):
    target_user_id = payload.user_id or current_user["id"]
    if target_user_id != current_user["id"] and not current_user.get("is_admin"):
        raise HTTPException(403, "Puoi aggiungere soltanto la tua presenza")
    if payload.date < today_italy().isoformat():
        raise HTTPException(400, "Non puoi aggiungerti a un turno già trascorso")

    volunteer = await db.users.find_one({"id": target_user_id}, {"_id": 0})
    if not volunteer:
        raise HTTPException(404, "Volontario non trovato")
    if volunteer.get("role") != ROLE_VOLONTARIO:
        raise HTTPException(400, "Solo un profilo Volontario può usare questa funzione")

    duplicate = await db.volunteer_attendances.find_one(
        {
            "date": payload.date,
            "shift_type": payload.shift_type,
            "user_id": target_user_id,
        },
        {"_id": 0},
    )
    if duplicate:
        raise HTTPException(409, "Il volontario è già presente in questo turno")

    attendance = {
        "id": str(uuid.uuid4()),
        "date": payload.date,
        "shift_type": payload.shift_type,
        "user_id": target_user_id,
        "user_name": volunteer["name"],
        "created_at": now_iso(),
    }
    await db.volunteer_attendances.insert_one(attendance.copy())
    if current_user["id"] != target_user_id:
        await create_notification(
            target_user_id,
            "Presenza volontaria aggiunta",
            f"Sei stato aggiunto al turno {payload.shift_type} del {format_iso_date_it(payload.date)}",
            "shift",
        )
    return VolunteerAttendance(**attendance)


@api_router.delete("/volunteer-attendances/{attendance_id}")
async def delete_volunteer_attendance(
    attendance_id: str,
    current_user: dict = Depends(get_current_user),
):
    attendance = await db.volunteer_attendances.find_one({"id": attendance_id}, {"_id": 0})
    if not attendance:
        raise HTTPException(404, "Presenza volontaria non trovata")
    if attendance["user_id"] != current_user["id"] and not current_user.get("is_admin"):
        raise HTTPException(403, "Puoi rimuovere soltanto la tua presenza")
    if attendance["date"] < today_italy().isoformat() and not current_user.get("is_admin"):
        raise HTTPException(409, "Non puoi rimuovere una presenza già trascorsa")

    await db.volunteer_attendances.delete_one({"id": attendance_id})
    if current_user["id"] != attendance["user_id"]:
        await create_notification(
            attendance["user_id"],
            "Presenza volontaria rimossa",
            f"La tua presenza nel turno {attendance['shift_type']} del {format_iso_date_it(attendance['date'])} è stata rimossa",
            "shift",
        )
    return {"ok": True}


# ===== SHIFTS =====
def pending_swaps_for_shifts(shift_filter):
    return {
        "status": "pending",
        "$or": [{"shift_id": shift_filter}, {"return_shift_id": shift_filter}],
    }


@api_router.get("/shifts", response_model=List[Shift])
async def list_shifts(
    month: Optional[str] = None,
    user_id: Optional[str] = None,
    date_str: Optional[str] = None,
    _: dict = Depends(get_current_user),
):
    query = {}
    if month:
        month = validate_month_string(month)
        query["date"] = {"$regex": f"^{month}"}
    if user_id:
        query["user_id"] = user_id
    if date_str:
        try:
            query["date"] = validate_iso_date(date_str)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    shifts = await db.shifts.find(query, {"_id": 0}).sort("date", 1).to_list(2000)
    return [Shift(**s) for s in shifts]


@api_router.put("/shift-teams", response_model=List[Shift])
async def upsert_shift_team(
    payload: ShiftTeamUpsert,
    _: dict = Depends(require_admin),
):
    """Create or update a complete team while preserving existing shift IDs."""
    users = await db.users.find(
        {"id": {"$in": payload.user_ids}},
        {"_id": 0},
    ).to_list(3)
    if len(users) != 3:
        raise HTTPException(404, "Uno o più utenti non sono stati trovati")

    by_id = {user["id"]: user for user in users}
    roles = payload.roles if payload.roles is not None else [by_id[uid]["role"] for uid in payload.user_ids]
    users_by_role = {role: by_id[uid] for role, uid in zip(roles, payload.user_ids)}
    if set(users_by_role) != OPERATIONAL_ROLES:
        raise HTTPException(
            400,
            "La squadra deve avere un Autista, un Capoturno e un Soccorritore",
        )

    current_team = await db.shifts.find(
        {"date": payload.date, "shift_type": payload.shift_type},
        {"_id": 0},
    ).to_list(20)
    current_ids = [shift["id"] for shift in current_team]
    existing_assignments = {(shift["role"], shift["user_id"]) for shift in current_team}

    for role, user in users_by_role.items():
        check_assignment_role(
            user, role, payload.confirm_secondary_roles,
            already_assigned=(role, user["id"]) in existing_assignments,
        )
        await validate_shift_assignment(
            date_str=payload.date,
            shift_type=payload.shift_type,
            user=user,
            role=role,
            exclude_shift_ids=current_ids,
            manual_afternoon_recovery=True,
            recovery_confirmed=(
                user["id"] in payload.confirm_recovery_user_ids
                or (role, user["id"]) in existing_assignments
            ),
        )

    current_by_role = {}
    for shift in current_team:
        current_by_role.setdefault(shift.get("role"), shift)

    kept_ids = []
    changed_shift_ids = []
    changed_users = []
    for role in (ROLE_AUTISTA, ROLE_CAPOTURNO, ROLE_SOCCORRITORE):
        user = users_by_role[role]
        current = current_by_role.get(role)
        if current:
            kept_ids.append(current["id"])
            await db.shifts.update_one(
                {"id": current["id"]},
                {"$set": {
                    "date": payload.date,
                    "shift_type": payload.shift_type,
                    "user_id": user["id"],
                    "user_name": user["name"],
                    "role": role,
                }},
            )
            if current.get("user_id") != user["id"]:
                changed_shift_ids.append(current["id"])
                changed_users.append(user["id"])
        else:
            shift_id = str(uuid.uuid4())
            kept_ids.append(shift_id)
            changed_users.append(user["id"])
            await db.shifts.insert_one({
                "id": shift_id,
                "date": payload.date,
                "shift_type": payload.shift_type,
                "user_id": user["id"],
                "user_name": user["name"],
                "role": role,
                "created_at": now_iso(),
            })

    removed_ids = [shift_id for shift_id in current_ids if shift_id not in kept_ids]
    if removed_ids:
        await db.shifts.delete_many({"id": {"$in": removed_ids}})
    invalidated_swap_ids = list(dict.fromkeys([*removed_ids, *changed_shift_ids]))
    if invalidated_swap_ids:
        await db.swaps.delete_many(pending_swaps_for_shifts({"$in": invalidated_swap_ids}))

    if changed_users:
        await create_notifications(
            changed_users,
            "Turno assegnato",
            f"Sei stato assegnato al turno {payload.shift_type} del {format_iso_date_it(payload.date)}",
            "shift",
        )

    team = await db.shifts.find(
        {"date": payload.date, "shift_type": payload.shift_type},
        {"_id": 0},
    ).to_list(3)
    role_order = {
        ROLE_AUTISTA: 0,
        ROLE_CAPOTURNO: 1,
        ROLE_SOCCORRITORE: 2,
    }
    team.sort(key=lambda shift: role_order.get(shift["role"], 99))
    return [Shift(**shift) for shift in team]


@api_router.delete("/shift-teams")
async def delete_shift_team(
    date_str: str,
    shift_type: Literal["Mattina", "Pomeriggio", "Trasporti", "Notte"],
    _: dict = Depends(require_admin),
):
    try:
        date_str = validate_iso_date(date_str)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    team = await db.shifts.find(
        {"date": date_str, "shift_type": shift_type},
        {"_id": 0, "id": 1},
    ).to_list(20)
    if not team:
        raise HTTPException(404, "Squadra non trovata")

    shift_ids = [shift["id"] for shift in team]
    await db.shifts.delete_many({"id": {"$in": shift_ids}})
    await db.swaps.delete_many(pending_swaps_for_shifts({"$in": shift_ids}))
    return {"ok": True, "deleted": len(shift_ids)}


@api_router.post("/shifts/import")
async def import_shift_teams(
    payload: ShiftImportRequest,
    _: dict = Depends(require_admin),
):
    """Validate a monthly roster completely, then update or replace its teams."""
    team_keys = [(team.date, team.shift_type) for team in payload.teams]
    if len(set(team_keys)) != len(team_keys):
        raise HTTPException(400, "Il file contiene due righe per la stessa data e lo stesso turno")

    months = {
        *(team.date[:7] for team in payload.teams),
        *(absence.start_date[:7] for absence in payload.absences),
        *(absence.end_date[:7] for absence in payload.absences),
    }
    if len(months) != 1:
        raise HTTPException(400, "Ogni importazione deve contenere un solo mese")
    month_prefix = next(iter(months))
    year, month = (int(part) for part in month_prefix.split("-"))

    referenced_user_ids = list(dict.fromkeys(
        [
            *(
                user_id
                for team in payload.teams
                for user_id in team.user_ids
            ),
            *(absence.user_id for absence in payload.absences),
        ]
    ))
    users = await db.users.find(
        {"id": {"$in": referenced_user_ids}},
        {"_id": 0},
    ).to_list(500)
    users_by_id = {user["id"]: user for user in users}
    if len(users_by_id) != len(referenced_user_ids):
        raise HTTPException(404, "Uno o più utenti del file non sono stati trovati")

    prepared_teams = []
    for team in payload.teams:
        selected = [users_by_id[user_id] for user_id in team.user_ids]
        # The CSV/frontend always sends the three IDs in column order:
        # Autista, Capoturno, Soccorritore. This preserves the role actually
        # covered in this shift even when it differs from the user's main group.
        selected_by_role = dict(zip(IMPORT_ROLE_ORDER, selected))
        for imported_role, user in selected_by_role.items():
            check_assignment_role(user, imported_role, payload.confirm_secondary_roles)
        prepared_teams.append((team, selected_by_role))

    prepared_absences = []
    absence_keys = set()
    for absence in payload.absences:
        user = users_by_id[absence.user_id]
        if user.get("role") not in OPERATIONAL_ROLES:
            raise HTTPException(400, "Non puoi importare assenze per i volontari")
        key = (absence.user_id, absence.start_date, absence.end_date, absence.absence_type)
        if key in absence_keys:
            raise HTTPException(400, f"L'assenza di {user['name']} è presente due volte nel file")
        if any(
            existing.user_id == absence.user_id
            and existing.start_date <= absence.end_date
            and existing.end_date >= absence.start_date
            for existing, _ in prepared_absences
        ):
            raise HTTPException(400, f"Le righe di assenza di {user['name']} si sovrappongono")
        absence_keys.add(key)
        prepared_absences.append((absence, user))

    # Build the schedule that would exist after the import. Validation happens
    # before the first write, so a roster with an error never changes the calendar.
    existing_shifts = await db.shifts.find({}, {"_id": 0}).to_list(100000)
    imported_keys = set(team_keys)
    if payload.replace_month:
        retained_shifts = [
            shift for shift in existing_shifts
            if not shift.get("date", "").startswith(month_prefix)
        ]
    else:
        retained_shifts = [
            shift for shift in existing_shifts
            if (shift.get("date"), shift.get("shift_type")) not in imported_keys
        ]

    imported_assignments = []
    for team, selected_by_role in prepared_teams:
        for role in IMPORT_ROLE_ORDER:
            user = selected_by_role[role]
            imported_assignments.append({
                "date": team.date,
                "shift_type": team.shift_type,
                "user_id": user["id"],
                "user_name": user["name"],
                "role": role,
            })

    approved_leaves = await db.leaves.find(
        {"status": "approved", "user_id": {"$in": referenced_user_ids}},
        {"_id": 0},
    ).to_list(None)
    replaced_absence_types = (
        ["Malattia", "Ferie"] if payload.replace_imported_vacations else ["Malattia"]
    ) if payload.replace_month else []
    approved_leaves = [
        leave for leave in approved_leaves
        if not (
            leave.get("source") == "shift_import"
            and leave.get("import_month") == month_prefix
            and (
                leave.get("absence_type") in replaced_absence_types
                or (
                    leave.get("absence_type") != "Malattia"
                    and (
                        leave.get("user_id"),
                        leave.get("start_date"),
                        leave.get("end_date"),
                        leave.get("absence_type"),
                    ) in absence_keys
                )
            )
        )
    ]

    imported_absences = [
        {
            "id": str(uuid.uuid4()),
            "user_id": user["id"],
            "user_name": user["name"],
            "start_date": absence.start_date,
            "end_date": absence.end_date,
            "absence_type": absence.absence_type,
            "reason": None,
            "status": "approved",
            "source": "shift_import",
            "import_month": month_prefix,
            "created_at": now_iso(),
        }
        for absence, user in prepared_absences
    ]
    planned_leaves = [*approved_leaves, *imported_absences]
    validation_errors = []
    for assignment in imported_assignments:
        leave = next((
            item for item in planned_leaves
            if item["user_id"] == assignment["user_id"]
            and item["start_date"] <= assignment["date"] <= item["end_date"]
        ), None)
        if leave:
            validation_errors.append(
                f"{assignment['user_name']} risulta in {leave.get('absence_type', 'Ferie').casefold()} "
                f"il {format_iso_date_it(assignment['date'])}"
            )

    planned_shifts = [*retained_shifts, *imported_assignments]
    for absence in imported_absences:
        conflicting_shifts = [
            shift for shift in planned_shifts
            if shift.get("user_id") == absence["user_id"]
            and absence["start_date"] <= shift.get("date", "") <= absence["end_date"]
        ]
        if conflicting_shifts:
            validation_errors.append(
                f"{absence['user_name']} ha {len(conflicting_shifts)} turni nel periodo di {absence['absence_type'].casefold()}"
            )
        overlapping_leave = next((
            leave for leave in approved_leaves
            if leave.get("user_id") == absence["user_id"]
            and leave.get("start_date", "") <= absence["end_date"]
            and leave.get("end_date", "") >= absence["start_date"]
            and absence["absence_type"] != leave.get("absence_type", "Ferie")
        ), None)
        if overlapping_leave:
            validation_errors.append(
                f"{absence['user_name']} ha già un'assenza sovrapposta dal "
                f"{format_iso_date_it(overlapping_leave['start_date'])} al "
                f"{format_iso_date_it(overlapping_leave['end_date'])}"
            )
    shifts_by_user_day = defaultdict(set)
    for shift in planned_shifts:
        user_id = shift.get("user_id")
        shift_date = shift.get("date")
        if not user_id or not shift_date:
            continue
        shifts_by_user_day[user_id, shift_date].add(shift.get("shift_type"))

    for assignment in imported_assignments:
        assigned_date = date.fromisoformat(assignment["date"])
        user_id = assignment["user_id"]
        previous_day = (assigned_date - timedelta(days=1)).isoformat()
        today_shifts = shifts_by_user_day[user_id, assignment["date"]]
        # An admin's explicit CSV roster can include the same limited
        # afternoon-after-night exception as the manual team editor.
        # Check the final roster, including shifts retained outside this import.
        if SHIFT_NOTTE in shifts_by_user_day[user_id, previous_day]:
            if today_shifts != {SHIFT_POMERIGGIO}:
                validation_errors.append(
                    f"{assignment['user_name']} è in smontante/riposo il "
                    f"{format_iso_date_it(assignment['date'])}"
                )
        if assignment["shift_type"] == SHIFT_NOTTE:
            following_day = (assigned_date + timedelta(days=1)).isoformat()
            if shifts_by_user_day[user_id, following_day] - {SHIFT_POMERIGGIO}:
                validation_errors.append(
                    f"{assignment['user_name']} ha un turno nel giorno successivo alla notte "
                    f"del {format_iso_date_it(assignment['date'])}"
                )

    validation_errors = list(dict.fromkeys(validation_errors))
    if validation_errors:
        preview = "; ".join(validation_errors[:8])
        remaining = len(validation_errors) - 8
        if remaining > 0:
            preview += f"; e altri {remaining} errori"
        raise HTTPException(409, f"Importazione non eseguita: {preview}")

    # Same-type sickness already recorded is not an error: preserve the
    # original records (and their provenance), inserting only uncovered days.
    # This also makes overlapping re-imports idempotent.
    absences_to_write = []
    for absence in imported_absences:
        if absence["absence_type"] != "Malattia":
            absences_to_write.append(absence)
            continue
        start = date.fromisoformat(absence["start_date"])
        end = date.fromisoformat(absence["end_date"])
        covered = set()
        for leave in approved_leaves:
            if (
                leave["user_id"] == absence["user_id"]
                and leave.get("absence_type") == "Malattia"
                and leave["start_date"] <= absence["end_date"]
                and leave["end_date"] >= absence["start_date"]
            ):
                first = max(start, date.fromisoformat(leave["start_date"]))
                last = min(end, date.fromisoformat(leave["end_date"]))
                covered.update(first + timedelta(days=i) for i in range((last - first).days + 1))
        cursor = start
        while cursor <= end:
            if cursor in covered:
                cursor += timedelta(days=1)
                continue
            first = cursor
            while cursor <= end and cursor not in covered:
                cursor += timedelta(days=1)
            absences_to_write.append({
                **absence,
                "id": str(uuid.uuid4()),
                "start_date": first.isoformat(),
                "end_date": (cursor - timedelta(days=1)).isoformat(),
            })

    invalidated_shift_ids = []
    if payload.replace_month:
        replaced = [
            shift for shift in existing_shifts
            if shift.get("date", "").startswith(month_prefix)
        ]
        invalidated_shift_ids.extend(
            shift["id"] for shift in replaced if shift.get("id")
        )
        await db.shifts.delete_many({"date": {"$regex": f"^{month_prefix}"}})
        await db.leaves.delete_many({
            "source": "shift_import",
            "import_month": month_prefix,
            "absence_type": {"$in": replaced_absence_types},
        })

    for team, selected_by_role in prepared_teams:
        current_team = []
        if not payload.replace_month:
            current_team = await db.shifts.find(
                {"date": team.date, "shift_type": team.shift_type},
                {"_id": 0},
            ).to_list(20)
        current_by_role = {}
        for shift in current_team:
            current_by_role.setdefault(shift.get("role"), shift)

        kept_ids = []
        for role in IMPORT_ROLE_ORDER:
            user = selected_by_role[role]
            current = current_by_role.get(role)
            if current:
                kept_ids.append(current["id"])
                if current.get("user_id") != user["id"]:
                    invalidated_shift_ids.append(current["id"])
                await db.shifts.update_one(
                    {"id": current["id"]},
                    {"$set": {
                        "date": team.date,
                        "shift_type": team.shift_type,
                        "user_id": user["id"],
                        "user_name": user["name"],
                        "role": role,
                    }},
                )
            else:
                shift_id = str(uuid.uuid4())
                kept_ids.append(shift_id)
                await db.shifts.insert_one({
                    "id": shift_id,
                    "date": team.date,
                    "shift_type": team.shift_type,
                    "user_id": user["id"],
                    "user_name": user["name"],
                    "role": role,
                    "created_at": now_iso(),
                })

        removed_ids = [
            shift["id"] for shift in current_team
            if shift.get("id") and shift["id"] not in kept_ids
        ]
        if removed_ids:
            invalidated_shift_ids.extend(removed_ids)
            await db.shifts.delete_many({"id": {"$in": removed_ids}})

    for absence in absences_to_write:
        absence_query = {
            "source": "shift_import",
            "import_month": month_prefix,
            "user_id": absence["user_id"],
            "start_date": absence["start_date"],
            "end_date": absence["end_date"],
            "absence_type": absence["absence_type"],
        }
        existing_absence = await db.leaves.find_one(absence_query, {"_id": 0, "id": 1})
        if existing_absence:
            await db.leaves.update_one(
                absence_query,
                {"$set": {
                    "user_name": absence["user_name"],
                    "status": "approved",
                }},
            )
        else:
            await db.leaves.insert_one(absence.copy())

    invalidated_shift_ids = list(dict.fromkeys(invalidated_shift_ids))
    if invalidated_shift_ids:
        await db.swaps.delete_many(pending_swaps_for_shifts({"$in": invalidated_shift_ids}))

    if payload.teams:
        all_users = await db.users.find({}, {"_id": 0, "id": 1}).to_list(500)
        month_name = MONTH_NAMES_IT[month]
        await create_notifications(
            [user["id"] for user in all_users],
            "Turni aggiornati",
            f"Sono stati pubblicati i turni di {month_name} {year}. Apri il calendario per consultarli.",
            "shift",
        )
    return {
        "month": month_prefix,
        "teams": len(payload.teams),
        "assignments": len(imported_assignments),
        "absences": len(imported_absences),
        "replaced": payload.replace_month,
    }


@api_router.post("/shifts", response_model=Shift)
async def create_shift(payload: ShiftCreate, _: dict = Depends(require_admin)):
    user = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    role = payload.role or user["role"]
    check_assignment_role(user, role, payload.confirm_secondary_roles)
    await validate_shift_assignment(
        date_str=payload.date,
        shift_type=payload.shift_type,
        user=user,
        role=role,
    )
    shift = {
        "id": str(uuid.uuid4()),
        "date": payload.date,
        "shift_type": payload.shift_type,
        "user_id": payload.user_id,
        "user_name": user["name"],
        "role": role,
        "created_at": now_iso(),
    }
    await db.shifts.insert_one(shift.copy())
    await create_notification(
        payload.user_id,
        "Nuovo turno assegnato",
        f"Sei stato assegnato al turno {payload.shift_type} del {format_iso_date_it(payload.date)}",
        "shift",
    )
    return Shift(**shift)


@api_router.put("/shifts/{shift_id}", response_model=Shift)
async def update_shift(
    shift_id: str,
    payload: ShiftCreate,
    _: dict = Depends(require_admin),
):
    current = await db.shifts.find_one({"id": shift_id}, {"_id": 0})
    if not current:
        raise HTTPException(404, "Turno non trovato")

    user = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")

    role = payload.role or current["role"]
    check_assignment_role(
        user, role, payload.confirm_secondary_roles,
        already_assigned=(
            current["role"] == role and current["user_id"] == user["id"]
            and current["date"] == payload.date and current["shift_type"] == payload.shift_type
        ),
    )
    await validate_shift_assignment(
        date_str=payload.date,
        shift_type=payload.shift_type,
        user=user,
        role=role,
        exclude_shift_id=shift_id,
    )

    updates = {
        "date": payload.date,
        "shift_type": payload.shift_type,
        "user_id": user["id"],
        "user_name": user["name"],
        "role": role,
    }
    await db.shifts.update_one({"id": shift_id}, {"$set": updates})

    if (
        current["user_id"] != user["id"]
        or current["date"] != payload.date
        or current["shift_type"] != payload.shift_type
        or current["role"] != role
    ):
        await db.swaps.delete_many(pending_swaps_for_shifts(shift_id))
        await create_notification(
            user["id"],
            "Turno aggiornato",
            f"Sei stato assegnato al turno {payload.shift_type} del {format_iso_date_it(payload.date)}",
            "shift",
        )

    updated = await db.shifts.find_one({"id": shift_id}, {"_id": 0})
    return Shift(**updated)


@api_router.delete("/shifts/{shift_id}")
async def delete_shift(shift_id: str, _: dict = Depends(require_admin)):
    shift = await db.shifts.find_one({"id": shift_id}, {"_id": 0})
    if not shift:
        raise HTTPException(404, "Turno non trovato")
    result = await db.shifts.delete_one({"id": shift_id})
    if result.deleted_count == 0:
        raise HTTPException(404, "Turno non trovato")
    await db.swaps.delete_many(pending_swaps_for_shifts(shift_id))
    return {"ok": True}


@api_router.post("/shifts/generate")
async def generate_shifts(req: GenerateRequest, _: dict = Depends(require_admin)):
    """Generate a validated month without silently breaking rest or leave rules."""
    year, month = req.year, req.month
    _, num_days = cal_mod.monthrange(year, month)
    month_prefix = f"{year:04d}-{month:02d}"

    if not req.overwrite:
        existing = await db.shifts.count_documents({"date": {"$regex": f"^{month_prefix}"}})
        if existing > 0:
            raise HTTPException(400, "Turni già esistenti. Usa overwrite=true per sovrascrivere.")

    users = await db.users.find({}, {"_id": 0}).to_list(100)
    autisti = [u for u in users if u["role"] == ROLE_AUTISTA]
    capoturni = [u for u in users if u["role"] == ROLE_CAPOTURNO]
    soccorritori = [u for u in users if u["role"] == ROLE_SOCCORRITORE]

    pools = {
        ROLE_AUTISTA: autisti,
        ROLE_CAPOTURNO: capoturni,
        ROLE_SOCCORRITORE: soccorritori,
    }
    for role, pool in pools.items():
        if len(pool) < 5:
            raise HTTPException(
                409,
                f"Servono almeno 5 membri nel gruppo {role} per rispettare notte e smontante",
            )

    # Target-month shifts are excluded from fairness calculations when overwriting.
    all_shifts = await db.shifts.find({}, {"_id": 0}).to_list(100000)
    historical_shifts = [s for s in all_shifts if not s.get("date", "").startswith(month_prefix)]
    total_load = defaultdict(int)
    holiday_load = defaultdict(int)
    shift_type_load = defaultdict(int)
    previous_year_holiday_workers = defaultdict(set)
    for s in historical_shifts:
        total_load[s["user_id"]] += 1
        shift_type_load[(s["user_id"], s.get("shift_type"))] += 1
        try:
            d = date.fromisoformat(s["date"])
            holiday_name = is_holiday(d)
            if holiday_name:
                holiday_load[s["user_id"]] += 1
                if d.year == year - 1:
                    previous_year_holiday_workers[holiday_name].add(s["user_id"])
        except Exception:
            pass

    # Approved leaves to skip
    leaves = await db.leaves.find({"status": "approved"}, {"_id": 0}).to_list(1000)

    def is_on_leave(uid: str, d: date) -> bool:
        for lv in leaves:
            if lv["user_id"] != uid:
                continue
            try:
                start = date.fromisoformat(lv["start_date"])
                end = date.fromisoformat(lv["end_date"])
                if start <= d <= end:
                    return True
            except Exception:
                continue
        return False

    created = []
    busy_today = defaultdict(set)
    rest_until = defaultdict(str)

    # Carry the smontante day into the new month from a night on the previous day.
    first_day = date(year, month, 1)
    previous_month_dates = {(first_day - timedelta(days=1)).isoformat()}
    for shift in historical_shifts:
        if shift.get("shift_type") != SHIFT_NOTTE or shift.get("date") not in previous_month_dates:
            continue
        night_date = date.fromisoformat(shift["date"])
        rest_end = (night_date + timedelta(days=1)).isoformat()
        rest_until[shift["user_id"]] = max(rest_until[shift["user_id"]], rest_end)

    def is_resting(uid: str, d: date) -> bool:
        until = rest_until.get(uid)
        return bool(until) and d.isoformat() <= until

    def pick_user(pool, d: date, shift_type: str, holiday_name: Optional[str]):
        d_iso = d.isoformat()
        candidates = [
            u
            for u in pool
            if not is_on_leave(u["id"], d)
            and u["id"] not in busy_today[d_iso]
            and not is_resting(u["id"], d)
        ]
        if not candidates:
            role = pool[0]["role"] if pool else "sconosciuto"
            raise HTTPException(
                409,
                f"Impossibile coprire {shift_type} del {d_iso} per il gruppo {role}: verifica ferie e riposi",
            )

        if holiday_name:
            candidates.sort(
                key=lambda u: (
                    u["id"] in previous_year_holiday_workers[holiday_name],
                    holiday_load[u["id"]],
                    shift_type_load[(u["id"], shift_type)],
                    total_load[u["id"]],
                    u["name"],
                )
            )
        else:
            candidates.sort(
                key=lambda u: (
                    shift_type_load[(u["id"], shift_type)],
                    total_load[u["id"]],
                    u["name"],
                )
            )
        return candidates[0]

    for day in range(1, num_days + 1):
        d = date(year, month, day)
        d_str = d.isoformat()
        holiday_name = is_holiday(d)

        for shift_type in GENERATED_SHIFT_TYPES:
            assignments = []
            a = pick_user(autisti, d, shift_type, holiday_name)
            assignments.append((a, shift_type))
            busy_today[d_str].add(a["id"])

            c = pick_user(capoturni, d, shift_type, holiday_name)
            assignments.append((c, shift_type))
            busy_today[d_str].add(c["id"])

            s = pick_user(soccorritori, d, shift_type, holiday_name)
            assignments.append((s, shift_type))
            busy_today[d_str].add(s["id"])

            # If Notte: the next day is Smontante.
            if shift_type == SHIFT_NOTTE:
                rest_end = (d + timedelta(days=1)).isoformat()
                for user, _ in assignments:
                    rest_until[user["id"]] = rest_end

            for user, st in assignments:
                shift = {
                    "id": str(uuid.uuid4()),
                    "date": d_str,
                    "shift_type": st,
                    "user_id": user["id"],
                    "user_name": user["name"],
                    "role": user["role"],
                    "created_at": now_iso(),
                }
                created.append(shift)
                total_load[user["id"]] += 1
                shift_type_load[(user["id"], st)] += 1
                if holiday_name:
                    holiday_load[user["id"]] += 1

    # Destructive overwrite happens only after a complete replacement has been built.
    if req.overwrite:
        replaced_shifts = await db.shifts.find(
            {"date": {"$regex": f"^{month_prefix}"}},
            {"_id": 0, "id": 1},
        ).to_list(5000)
        replaced_ids = [shift["id"] for shift in replaced_shifts]
        await db.shifts.delete_many({"date": {"$regex": f"^{month_prefix}"}})
        if replaced_ids:
            await db.swaps.delete_many(
                pending_swaps_for_shifts({"$in": replaced_ids})
            )
    if created:
        await db.shifts.insert_many([s.copy() for s in created])

    audience = [user["id"] for user in users]
    month_name = MONTH_NAMES_IT[month]
    if req.overwrite:
        notification_title = "Turni aggiornati"
        notification_body = (
            f"Sono stati aggiornati i turni di {month_name} {year}. "
            "Apri il calendario per consultarli."
        )
    else:
        notification_title = "Nuovi turni pubblicati"
        notification_body = (
            f"Sono stati pubblicati i turni di {month_name} {year}. "
            "Apri il calendario per consultarli."
        )
    await create_notifications(
        audience,
        notification_title,
        notification_body,
        "shift",
    )

    return {"created": len(created), "month": month_prefix, "people_per_shift": 3}


# ===== SWAPS =====
@api_router.get("/swaps", response_model=List[SwapRequest])
async def list_swaps(
    user_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    if user_id:
        ensure_self_or_admin(current_user, user_id)
    elif not current_user.get("is_admin"):
        user_id = current_user["id"]
    query = {}
    if user_id:
        query = {"$or": [{"from_user_id": user_id}, {"to_user_id": user_id}]}
    swaps = await db.swaps.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [SwapRequest(**s) for s in swaps]


@api_router.post("/swaps", response_model=SwapRequest)
@api_router.post("/swaps/exchanges", response_model=SwapRequest)
async def create_swap(
    payload: SwapCreate,
    current_user: dict = Depends(get_current_user),
):
    ensure_self_or_admin(current_user, payload.from_user_id)
    if not payload.return_shift_id:
        raise HTTPException(400, "Uno scambio richiede due turni. Aggiorna l’app e seleziona anche il turno del collega.")
    from_user = await db.users.find_one({"id": payload.from_user_id}, {"_id": 0})
    to_user = await db.users.find_one({"id": payload.to_user_id}, {"_id": 0})
    shift = await db.shifts.find_one({"id": payload.shift_id}, {"_id": 0})
    if not from_user or not to_user:
        raise HTTPException(404, "Utente non trovato")
    if not shift:
        raise HTTPException(404, "Turno non trovato")
    if payload.from_user_id == payload.to_user_id:
        raise HTTPException(400, "Seleziona un collega diverso")
    if shift["user_id"] != payload.from_user_id:
        raise HTTPException(403, "Puoi scambiare soltanto un tuo turno")
    return_shift = await db.shifts.find_one({"id": payload.return_shift_id}, {"_id": 0})
    if not return_shift or return_shift["user_id"] != payload.to_user_id:
        raise HTTPException(400, "Seleziona un turno assegnato al collega")
    if shift["role"] not in allowed_shift_roles(to_user):
        raise HTTPException(400, f"{to_user['name']} non è abilitato come {shift['role']}")
    check_assignment_role(from_user, return_shift["role"], payload.confirm_secondary_roles)
    if min(shift["date"], return_shift["date"]) < today_italy().isoformat():
        raise HTTPException(400, "Non puoi richiedere lo scambio di un turno passato")
    pair = [shift["id"], return_shift["id"]]
    pending = await db.swaps.find_one(
        pending_swaps_for_shifts({"$in": pair}),
        {"_id": 0},
    )
    if pending:
        raise HTTPException(409, "Esiste già una richiesta pendente per questo turno")

    swap = {
        "id": str(uuid.uuid4()),
        "from_user_id": payload.from_user_id,
        "from_user_name": from_user["name"],
        "to_user_id": payload.to_user_id,
        "to_user_name": to_user["name"],
        "shift_id": payload.shift_id,
        "shift_date": shift["date"],
        "shift_type": shift["shift_type"],
        "shift_role": shift["role"],
        "return_shift_id": return_shift["id"],
        "return_shift_date": return_shift["date"],
        "return_shift_type": return_shift["shift_type"],
        "return_shift_role": return_shift["role"],
        "confirmed_return_role": return_shift["role"] if payload.confirm_secondary_roles else None,
        "status": "pending",
        "created_at": now_iso(),
        "message": payload.message,
    }
    await db.swaps.insert_one(swap.copy())
    await create_notification(
        payload.to_user_id,
        "Richiesta scambio turno",
        f"{from_user['name']} ti propone: tu prendi {shift['shift_type']} del {format_iso_date_it(shift['date'])}, "
        f"{from_user['name']} prende {return_shift['shift_type']} del {format_iso_date_it(return_shift['date'])}.",
        "swap",
    )
    return SwapRequest(**swap)


async def apply_swap_in_transaction(swap_id: str, confirmed: bool, session):
    swap = await db.swaps.find_one({"id": swap_id, "status": "pending"}, {"_id": 0}, session=session)
    if not swap:
        raise HTTPException(409, "Scambio già elaborato o non più disponibile")
    if not swap.get("return_shift_id"):
        raise HTTPException(409, "La richiesta precedente contiene un solo turno. Annullala e creane una nuova.")
    if swap["shift_id"] == swap["return_shift_id"] or swap["from_user_id"] == swap["to_user_id"]:
        raise HTTPException(409, "Lo scambio deve coinvolgere due turni e due persone diverse")
    assignments = []
    for prefix, owner, recipient in (("", "from", "to"), ("return_", "to", "from")):
        expected = {
            "id": swap[f"{prefix}shift_id"],
            "date": swap[f"{prefix}shift_date"],
            "shift_type": swap[f"{prefix}shift_type"],
            "role": swap[f"{prefix}shift_role"],
            "user_id": swap[f"{owner}_user_id"],
        }
        if expected["date"] < today_italy().isoformat():
            raise HTTPException(409, "Non puoi scambiare un turno passato")
        if not await db.shifts.find_one(expected, {"_id": 0}, session=session):
            raise HTTPException(409, "Uno dei turni è stato modificato: crea una nuova richiesta")
        user = await db.users.find_one({"id": swap[f"{recipient}_user_id"]}, {"_id": 0}, session=session)
        if not user:
            raise HTTPException(404, "Utente non trovato")
        role = expected["role"]
        check_assignment_role(user, role, confirmed if not prefix else swap.get("confirmed_return_role") == role)
        assignments.append((expected, user))

    pair = [shift["id"] for shift, _ in assignments]
    for shift, user in assignments:
        await validate_shift_assignment(
            date_str=shift["date"], shift_type=shift["shift_type"], user=user, role=shift["role"],
            exclude_shift_ids=pair, session=session,
        )
    for shift, user in assignments:
        result = await db.shifts.update_one(
            shift, {"$set": {"user_id": user["id"], "user_name": user["name"]}}, session=session,
        )
        if not result.matched_count:
            raise HTTPException(409, "Uno dei turni è stato modificato: crea una nuova richiesta")
    result = await db.swaps.update_one(
        {"id": swap_id, "status": "pending"}, {"$set": {"status": "accepted"}}, session=session,
    )
    if not result.matched_count:
        raise HTTPException(409, "Scambio già elaborato")


async def accept_swap_atomically(swap_id: str, confirmed: bool):
    try:
        async with await db.client.start_session() as session:
            await session.with_transaction(lambda active: apply_swap_in_transaction(swap_id, confirmed, active))
    except PyMongoError as exc:
        logging.exception("Impossibile confermare lo scambio %s", swap_id)
        raise HTTPException(503, "Non è stato possibile confermare lo scambio. Aggiorna la lista prima di riprovare.") from exc


@api_router.patch("/swaps/{swap_id}")
@api_router.patch("/swaps/{swap_id}/exchange")
async def respond_swap(
    swap_id: str,
    action: str,
    current_user: dict = Depends(get_current_user),
    confirm_secondary_roles: bool = False,
    confirm_return_shift_id: Optional[str] = None,
):
    if action not in ["accept", "reject", "cancel"]:
        raise HTTPException(400, "Azione non valida")
    swap = await db.swaps.find_one({"id": swap_id}, {"_id": 0})
    if not swap:
        raise HTTPException(404, "Scambio non trovato")
    if swap["status"] != "pending":
        raise HTTPException(409, "Scambio già elaborato")

    if action == "cancel":
        if current_user["id"] != swap["from_user_id"] and not current_user.get("is_admin"):
            raise HTTPException(403, "Solo il richiedente può annullare lo scambio")
        result = await db.swaps.update_one(
            {"id": swap_id, "status": "pending"},
            {"$set": {"status": "cancelled"}},
        )
        if not result.matched_count:
            raise HTTPException(409, "Scambio già elaborato")
        await create_notification(
            swap["to_user_id"],
            "Scambio annullato",
            f"{swap['from_user_name']} ha annullato la richiesta per il turno {swap['shift_type']} del {format_iso_date_it(swap['shift_date'])}",
            "swap",
        )
        if current_user["id"] != swap["from_user_id"]:
            await create_notification(
                swap["from_user_id"],
                "Scambio annullato dall'amministratore",
                f"La richiesta per il turno {swap['shift_type']} del {format_iso_date_it(swap['shift_date'])} è stata annullata",
                "swap",
            )
        return {"ok": True, "status": "cancelled"}

    if current_user["id"] != swap["to_user_id"] and not current_user.get("is_admin"):
        raise HTTPException(403, "Solo il destinatario può rispondere allo scambio")

    if action == "accept":
        if not swap.get("return_shift_id"):
            raise HTTPException(409, "La richiesta precedente contiene un solo turno. Annullala e creane una nuova.")
        if confirm_return_shift_id != swap["return_shift_id"]:
            raise HTTPException(409, "Aggiorna l’app per visualizzare e confermare entrambi i turni.")
        await accept_swap_atomically(swap_id, confirm_secondary_roles)
        new_status = "accepted"
    else:
        new_status = "rejected"
        result = await db.swaps.update_one({"id": swap_id, "status": "pending"}, {"$set": {"status": new_status}})
        if not result.matched_count:
            raise HTTPException(409, "Scambio già elaborato")

    await create_notification(
        swap["from_user_id"],
        f"Scambio {('accettato' if action == 'accept' else 'rifiutato')}",
        f"{swap['to_user_name']} ha {('accettato' if action == 'accept' else 'rifiutato')} il tuo scambio",
        "swap",
    )
    return {"ok": True, "status": new_status}


# ===== LEAVES =====
@api_router.get("/leave-balances")
async def list_leave_balances(_: dict = Depends(require_admin)):
    users = await db.users.find(
        {"role": {"$in": list(OPERATIONAL_ROLES)}},
        {"_id": 0, "pin_hash": 0},
    ).sort("name", 1).to_list(200)
    leaves = await db.leaves.find(
        {"status": "approved"},
        {"_id": 0},
    ).to_list(2000)
    leaves_by_user = defaultdict(list)
    for leave in leaves:
        leaves_by_user[leave["user_id"]].append(leave)
    today = today_italy()
    return [
        {
            "user_id": user["id"],
            "user_name": user["name"],
            "role": user["role"],
            **calculate_leave_balance(
                user,
                leaves_by_user.get(user["id"], []),
                as_of=today,
            ),
        }
        for user in users
    ]


@api_router.put("/leave-balances/{user_id}")
async def update_leave_balance(
    user_id: str,
    payload: LeaveBalanceUpdate,
    _: dict = Depends(require_admin),
):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    if user.get("role") == ROLE_VOLONTARIO:
        raise HTTPException(400, "I volontari non maturano ferie nell'app")
    if payload.balance_date > today_italy().isoformat():
        raise HTTPException(400, "La data del saldo non può essere futura")
    await db.users.update_one(
        {"id": user_id},
        {
            "$set": {
                "leave_initial_balance": payload.initial_balance,
                "leave_balance_date": payload.balance_date,
            }
        },
    )
    updated_user = await db.users.find_one({"id": user_id}, {"_id": 0})
    leaves = await db.leaves.find(
        {"user_id": user_id, "status": "approved"},
        {"_id": 0},
    ).to_list(500)
    return {
        "user_id": user_id,
        "user_name": updated_user["name"],
        "role": updated_user["role"],
        **calculate_leave_balance(updated_user, leaves, as_of=today_italy()),
    }


@api_router.get("/leaves", response_model=List[LeaveRequest])
async def list_leaves(
    user_id: Optional[str] = None,
    status: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
):
    if user_id:
        ensure_self_or_admin(current_user, user_id)
    elif not current_user.get("is_admin"):
        colleagues = await db.users.find(
            {"role": current_user["role"], "id": {"$ne": current_user["id"]}},
            {"_id": 0, "id": 1},
        ).to_list(200)
        own_query = {"user_id": current_user["id"]}
        if status:
            own_query["status"] = status
        own = await db.leaves.find(own_query, {"_id": 0}).to_list(500)
        colleague_ids = [colleague["id"] for colleague in colleagues]
        team = []
        if status in (None, "approved"):
            team = await db.leaves.find(
                {"user_id": {"$in": colleague_ids}, "status": "approved"},
                {"_id": 0},
            ).to_list(500)
        for leave in team:
            leave["reason"] = None
        combined = own + team
        combined.sort(key=lambda leave: leave["created_at"], reverse=True)
        return [LeaveRequest(**leave) for leave in combined]
    query = {}
    if user_id:
        query["user_id"] = user_id
    if status:
        query["status"] = status
    leaves = await db.leaves.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)
    return [LeaveRequest(**lv) for lv in leaves]


@api_router.get("/leave-overview")
async def leave_overview(month: str, _: dict = Depends(require_admin)):
    year, month_number = map(int, validate_month_string(month).split("-"))
    first = date(year, month_number, 1)
    last = date(year, month_number, cal_mod.monthrange(year, month_number)[1])
    members = await db.users.find(
        {"role": {"$in": list(OPERATIONAL_ROLES)}},
        {"_id": 0, "id": 1, "name": 1, "role": 1},
    ).to_list(None)
    member_ranges = defaultdict(list)
    async for leave in db.leaves.find({
        "status": "approved",
        "user_id": {"$in": [member["id"] for member in members]},
        "$or": [{"absence_type": "Ferie"}, {"absence_type": {"$exists": False}}],
        "start_date": {"$lte": last.isoformat()},
        "end_date": {"$gte": first.isoformat()},
    }, {"_id": 0, "user_id": 1, "start_date": 1, "end_date": 1}):
        member_ranges[leave["user_id"]].append((
            max(first, date.fromisoformat(leave["start_date"])),
            min(last, date.fromisoformat(leave["end_date"])),
        ))
    return [
        {**member, "periods": [
            {"start_date": start.isoformat(), "end_date": end.isoformat()}
            for start, end in merge_date_ranges(member_ranges[member["id"]])
        ]}
        for member in sorted(members, key=lambda member: member["name"].casefold())
        if member["id"] in member_ranges
    ]


@api_router.get("/calendar-absences", response_model=List[CalendarAbsence])
async def list_calendar_absences(
    month: Optional[str] = None,
    date_str: Optional[str] = None,
    _: dict = Depends(get_current_user),
):
    if date_str:
        try:
            date_str = validate_iso_date(date_str)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        period_start = period_end = date_str
    elif month:
        try:
            year, month_number = (int(part) for part in month.split("-"))
            period_start = date(year, month_number, 1).isoformat()
            period_end = date(
                year,
                month_number,
                cal_mod.monthrange(year, month_number)[1],
            ).isoformat()
        except (TypeError, ValueError):
            raise HTTPException(400, "Mese non valido. Usa AAAA-MM")
    else:
        raise HTTPException(400, "Indica il mese o la data")

    absences = await db.leaves.find(
        {
            "absence_type": "Malattia",
            "status": "approved",
            "start_date": {"$lte": period_end},
            "end_date": {"$gte": period_start},
        },
        {"_id": 0, "reason": 0},
    ).sort("user_name", 1).to_list(500)
    return [CalendarAbsence(**absence) for absence in absences]


@api_router.post("/leaves", response_model=LeaveRequest)
async def create_leave(
    payload: LeaveCreate,
    current_user: dict = Depends(get_current_user),
):
    ensure_self_or_admin(current_user, payload.user_id)
    user = await db.users.find_one({"id": payload.user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    if user.get("role") == ROLE_VOLONTARIO:
        raise HTTPException(400, "I volontari non rientrano nella pianificazione delle ferie")
    is_sickness = payload.absence_type == "Malattia"
    if payload.start_date < today_italy().isoformat() and not is_sickness:
        raise HTTPException(400, "Non puoi richiedere ferie per un periodo già trascorso")
    overlapping = await db.leaves.find_one(
        {
            "user_id": payload.user_id,
            "status": {"$in": ["pending", "approved"]},
            "start_date": {"$lte": payload.end_date},
            "end_date": {"$gte": payload.start_date},
        },
        {"_id": 0},
    )
    if overlapping:
        raise HTTPException(409, "Esiste già una richiesta sovrapposta per questo periodo")
    if is_sickness:
        assigned_shifts = await db.shifts.count_documents({
            "user_id": payload.user_id,
            "date": {"$gte": payload.start_date, "$lte": payload.end_date},
        })
        if assigned_shifts:
            raise HTTPException(
                409,
                f"Riassegna prima i {assigned_shifts} turni presenti nel periodo di malattia",
            )
    leave = {
        "id": str(uuid.uuid4()),
        "user_id": payload.user_id,
        "user_name": user["name"],
        "start_date": payload.start_date,
        "end_date": payload.end_date,
        "absence_type": payload.absence_type,
        "reason": payload.reason,
        "status": "approved" if is_sickness else "pending",
        "created_at": now_iso(),
    }
    await db.leaves.insert_one(leave.copy())
    # Notify all members of same role group + admin (so admin always knows).
    # The reason is deliberately omitted from notifications shown to colleagues.
    same_role = await db.users.find({"role": user["role"], "id": {"$ne": user["id"]}}, {"_id": 0}).to_list(50)
    notified_ids = set()
    same_role_ids = [member["id"] for member in same_role]
    await create_notifications(
        same_role_ids,
        f"{payload.absence_type} registrata" if is_sickness else f"Richiesta {payload.absence_type.casefold()} da collega",
        f"{user['name']} risulta in malattia dal {format_iso_date_it(payload.start_date)} al {format_iso_date_it(payload.end_date)}"
        if is_sickness
        else f"{user['name']} ha richiesto {payload.absence_type.casefold()} dal {format_iso_date_it(payload.start_date)} al {format_iso_date_it(payload.end_date)}",
        "leave",
    )
    notified_ids.update(same_role_ids)
    # Also notify admin if not already notified and not the requester
    admins = await db.users.find({"is_admin": True}, {"_id": 0}).to_list(10)
    for adm in admins:
        if adm["id"] in notified_ids or adm["id"] == user["id"]:
            continue
        await create_notification(
            adm["id"],
            "Malattia registrata" if is_sickness else f"Richiesta {payload.absence_type.casefold()} da approvare",
            f"{user['name']} ({user['role']}) risulta in malattia dal {format_iso_date_it(payload.start_date)} al {format_iso_date_it(payload.end_date)}"
            if is_sickness
            else f"{user['name']} ({user['role']}) ha richiesto {payload.absence_type.casefold()} dal {format_iso_date_it(payload.start_date)} al {format_iso_date_it(payload.end_date)}",
            "leave",
        )
    if is_sickness and current_user["id"] != user["id"]:
        await create_notification(
            user["id"],
            "Malattia registrata",
            f"È stata registrata la tua malattia dal {format_iso_date_it(payload.start_date)} al {format_iso_date_it(payload.end_date)}",
            "leave",
        )
    return LeaveRequest(**leave)


@api_router.patch("/leaves/{leave_id}")
async def respond_leave(
    leave_id: str,
    action: str,
    _: dict = Depends(require_admin),
):
    if action not in ["approve", "reject"]:
        raise HTTPException(400, "Azione non valida")
    leave = await db.leaves.find_one({"id": leave_id}, {"_id": 0})
    if not leave:
        raise HTTPException(404, "Richiesta non trovata")
    if leave["status"] != "pending":
        raise HTTPException(409, "Richiesta già elaborata")
    if action == "approve":
        assigned_shifts = await db.shifts.count_documents(
            {
                "user_id": leave["user_id"],
                "date": {"$gte": leave["start_date"], "$lte": leave["end_date"]},
            }
        )
        if assigned_shifts:
            raise HTTPException(
                409,
                f"Riassegna prima i {assigned_shifts} turni presenti nel periodo richiesto",
            )
    new_status = "approved" if action == "approve" else "rejected"
    await db.leaves.update_one({"id": leave_id}, {"$set": {"status": new_status}})
    await create_notification(
        leave["user_id"],
        f"Richiesta {('approvata' if action == 'approve' else 'rifiutata')}",
        f"La tua richiesta dal {format_iso_date_it(leave['start_date'])} al {format_iso_date_it(leave['end_date'])} è stata {('approvata' if action == 'approve' else 'rifiutata')}",
        "leave",
    )
    return {"ok": True, "status": new_status}


@api_router.patch("/leaves/{leave_id}/cancel")
async def cancel_leave(
    leave_id: str,
    current_user: dict = Depends(get_current_user),
):
    leave = await db.leaves.find_one({"id": leave_id}, {"_id": 0})
    if not leave:
        raise HTTPException(404, "Richiesta non trovata")
    if current_user["id"] != leave["user_id"] and not current_user.get("is_admin"):
        raise HTTPException(403, "Puoi annullare soltanto le tue ferie")
    if leave["status"] not in ["pending", "approved"]:
        raise HTTPException(409, "Richiesta già elaborata")
    if leave["end_date"] < today_italy().isoformat():
        raise HTTPException(409, "Non puoi annullare un periodo già concluso")

    await db.leaves.update_one(
        {"id": leave_id},
        {"$set": {"status": "cancelled"}},
    )

    owner = await db.users.find_one({"id": leave["user_id"]}, {"_id": 0})
    if owner:
        absence_label = leave.get("absence_type", "Ferie").casefold()
        same_role = await db.users.find(
            {"role": owner["role"], "id": {"$ne": owner["id"]}},
            {"_id": 0, "id": 1},
        ).to_list(200)
        admins = await db.users.find(
            {"is_admin": True, "id": {"$ne": owner["id"]}},
            {"_id": 0, "id": 1},
        ).to_list(20)
        audience = [member["id"] for member in [*same_role, *admins]]
        await create_notifications(
            audience,
            "Assenza annullata",
            f"{owner['name']} ha annullato la richiesta di {absence_label} dal {format_iso_date_it(leave['start_date'])} al {format_iso_date_it(leave['end_date'])}",
            "leave",
        )
        if current_user["id"] != owner["id"]:
            await create_notification(
                owner["id"],
                "Assenza annullata dall'amministratore",
                f"La richiesta dal {format_iso_date_it(leave['start_date'])} al {format_iso_date_it(leave['end_date'])} è stata annullata",
                "leave",
            )

    return {"ok": True, "status": "cancelled"}


# ===== NOTIFICATIONS =====
@api_router.get("/notifications", response_model=List[Notification])
async def list_notifications(
    user_id: str,
    current_user: dict = Depends(get_current_user),
):
    ensure_self_or_admin(current_user, user_id)
    notifs = await db.notifications.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return [Notification(**n) for n in notifs]


@api_router.patch("/notifications/{notif_id}/read")
async def mark_read(notif_id: str, current_user: dict = Depends(get_current_user)):
    result = await db.notifications.update_one(
        {"id": notif_id, "user_id": current_user["id"]},
        {"$set": {"read": True}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Notifica non trovata")
    return {"ok": True}


@api_router.post("/notifications/mark-all-read")
async def mark_all_read(user_id: str, current_user: dict = Depends(get_current_user)):
    ensure_self_or_admin(current_user, user_id)
    await db.notifications.update_many({"user_id": user_id, "read": False}, {"$set": {"read": True}})
    return {"ok": True}


# ===== TRANSPORT RATES =====
@api_router.get("/transport-rates")
async def list_transport_rates(_: dict = Depends(get_current_user)):
    return {
        "origin": "Cabras",
        "updated_at": "2026-07-08",
        "rates": TRANSPORT_RATES,
        "rules": {
            "andata": "70 € + 1,10 €/km fino a 100 km + 0,90 €/km oltre 100 km",
            "andata_ritorno": "80 € + 1,60 €/km fino a 100 km + 1,00 €/km oltre 100 km",
            "visita_extra": 20,
            "rounding": 10,
        },
    }


@api_router.get("/transport-rates/estimate")
async def estimate_transport_rate(
    town: Optional[str] = None,
    km: Optional[float] = None,
    _: dict = Depends(get_current_user),
):
    clean_town = (town or "").strip()
    if not clean_town and km is None:
        raise HTTPException(400, "Inserisci una località oppure i chilometri")
    if clean_town and not 2 <= len(clean_town) <= 120:
        raise HTTPException(400, "Inserisci un nome di località valido")

    listed_rate = TRANSPORT_RATES_BY_NAME.get(normalize_town_name(clean_town)) if clean_town else None
    if listed_rate:
        return {
            "source": "tariffario",
            "official": True,
            "requested_town": clean_town,
            "display_name": listed_rate["paese"],
            **listed_rate,
        }

    if km is not None:
        try:
            prices = calculate_transport_prices(km)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "source": "manuale",
            "official": False,
            "requested_town": clean_town or "Località non in elenco",
            "display_name": clean_town or "Distanza inserita manualmente",
            "km": round(km, 1),
            **prices,
        }

    distance = await estimate_road_distance_from_cabras(clean_town)
    prices = calculate_transport_prices(distance["km"])
    return {
        "source": "openstreetmap",
        "official": False,
        "requested_town": clean_town,
        "display_name": distance["display_name"],
        "km": distance["km"],
        **prices,
    }


# ===== STATS =====
@api_router.get("/stats/{user_id}")
async def user_stats(
    user_id: str,
    year: Optional[int] = None,
    current_user: dict = Depends(get_current_user),
):
    ensure_self_or_admin(current_user, user_id)
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    query = {"user_id": user_id}
    if year:
        query["date"] = {"$regex": f"^{year:04d}"}
    shifts = await db.shifts.find(query, {"_id": 0}).to_list(5000)

    by_type = {
        SHIFT_MATTINA: 0,
        SHIFT_POMERIGGIO: 0,
        SHIFT_TRASPORTI: 0,
        SHIFT_NOTTE: 0,
    }
    holidays_worked = []
    total_hours = 0
    for s in shifts:
        if s["shift_type"] in by_type:
            by_type[s["shift_type"]] += 1
        hours_by_type = {
            SHIFT_MATTINA: 6,
            SHIFT_POMERIGGIO: 6,
            SHIFT_TRASPORTI: 8,
            SHIFT_NOTTE: 12,
        }
        total_hours += hours_by_type.get(s["shift_type"], 0)
        try:
            d = date.fromisoformat(s["date"])
            h = is_holiday(d)
            if h:
                holidays_worked.append({"date": s["date"], "name": h, "shift": s["shift_type"]})
        except Exception:
            pass

    leave_balance = {"configured": False, "monthly_accrual": 2.5}
    if user.get("role") != ROLE_VOLONTARIO:
        approved_leaves = await db.leaves.find(
            {"user_id": user_id, "status": "approved"},
            {"_id": 0},
        ).to_list(500)
        leave_balance = calculate_leave_balance(
            user,
            approved_leaves,
            as_of=today_italy(),
        )

    return {
        "total_shifts": len(shifts),
        "by_type": by_type,
        "total_hours": total_hours,
        "holidays_worked": holidays_worked,
        "leave_balance": leave_balance,
    }


# ===== EXPORT =====
@api_router.get("/export/{month}")
async def export_csv(month: str, _: dict = Depends(get_current_user)):
    """month: YYYY-MM"""
    month = validate_month_string(month)
    shifts = await db.shifts.find({"date": {"$regex": f"^{month}"}}, {"_id": 0}).sort("date", 1).to_list(5000)
    volunteer_attendances = await db.volunteer_attendances.find(
        {"date": {"$regex": f"^{month}"}},
        {"_id": 0},
    ).sort("date", 1).to_list(5000)
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Data", "Turno", "Orario", "Ruolo", "Nome"])
    times = {
        SHIFT_MATTINA: "08:00-14:00",
        SHIFT_POMERIGGIO: "14:00-20:00",
        SHIFT_TRASPORTI: "08:00-16:00",
        SHIFT_NOTTE: "20:00-08:00",
    }
    for s in shifts:
        writer.writerow([s["date"], s["shift_type"], times.get(s["shift_type"], ""), s["role"], s["user_name"]])
    for attendance in volunteer_attendances:
        writer.writerow([
            attendance["date"],
            attendance["shift_type"],
            times.get(attendance["shift_type"], ""),
            ROLE_VOLONTARIO,
            attendance["user_name"],
        ])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=turni_{month}.csv"},
    )


# ===== HOLIDAYS =====
@api_router.get("/holidays")
async def list_holidays(year: int, _: dict = Depends(get_current_user)):
    result = []
    for (m, d), name in FIXED_HOLIDAYS.items():
        result.append({"date": f"{year:04d}-{m:02d}-{d:02d}", "name": name})
    result.sort(key=lambda x: x["date"])
    return result


# ===== ADMIN MANAGEMENT =====
@api_router.patch("/users/{user_id}/admin")
async def set_admin(user_id: str, value: bool, _: dict = Depends(require_admin)):
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user:
        raise HTTPException(404, "Utente non trovato")
    if bool(user.get("is_admin")) == value:
        return {"ok": True, "is_admin": value}
    if not value:
        admin_count = await db.users.count_documents({"is_admin": True})
        if admin_count <= 1:
            raise HTTPException(400, "Deve rimanere almeno un amministratore")
    await db.users.update_one({"id": user_id}, {"$set": {"is_admin": value}})
    return {"ok": True, "is_admin": value}


# ===== ADMIN: delete month =====
@api_router.delete("/shifts/month/{month}")
async def delete_month(month: str, _: dict = Depends(require_admin)):
    month = validate_month_string(month)
    shifts = await db.shifts.find(
        {"date": {"$regex": f"^{month}"}},
        {"_id": 0, "id": 1},
    ).to_list(5000)
    shift_ids = [shift["id"] for shift in shifts]
    result = await db.shifts.delete_many({"date": {"$regex": f"^{month}"}})
    await db.volunteer_attendances.delete_many({"date": {"$regex": f"^{month}"}})
    if shift_ids:
        await db.swaps.delete_many(pending_swaps_for_shifts({"$in": shift_ids}))
    return {"deleted": result.deleted_count}


app.include_router(api_router)

cors_origins = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "*").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_credentials=False,
    allow_origins=cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)
