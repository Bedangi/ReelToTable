import asyncio
import calendar
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse

import jwt
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from pymongo import ASCENDING, AsyncMongoClient
from pymongo.errors import DuplicateKeyError, OperationFailure
from yt_dlp import YoutubeDL

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
JWT_SECRET = os.getenv("JWT_SECRET") or secrets.token_urlsafe(48)
JWT_ALGORITHM = "HS256"
COOKIE_NAME = "reeltotable_session"
SESSION_DAYS = 7
MAX_IMPORT_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024
MEAL_TYPE_OPTIONS = ("Breakfast", "Lunch", "Dinner", "Snack", "Dessert", "Other")
DIET_TYPE_OPTIONS = ("Vegetarian", "Non-vegetarian")
PANTRY_NAME_ALIASES = {
    "aubergine": "eggplant",
    "aubergines": "eggplant",
    "cilantro": "coriander",
    "courgette": "zucchini",
    "courgettes": "zucchini",
    "garbanzo": "chickpea",
    "garbanzos": "chickpea",
    "chilli": "chili",
    "chillies": "chili",
    "yoghurt": "yogurt",
}
PANTRY_PREPARATION_WORDS = {
    "chopped", "crushed", "cubed", "diced", "grated", "minced", "sliced", "finely",
}

app = FastAPI(title="ReelToTable API", version="1.0.0")
logger = logging.getLogger("reeltotable")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.mount("/icons", StaticFiles(directory=ROOT / "icons"), name="icons")
mongo_client: Optional[AsyncMongoClient] = None
mongo_db = None
import_jobs: dict[str, dict] = {}


class NutrientFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    energyKcal: float = Field(ge=0)
    proteinG: float = Field(ge=0)
    carbohydratesG: float = Field(ge=0)
    totalFatG: float = Field(ge=0)
    saturatedFatG: float = Field(ge=0)
    fiberG: float = Field(ge=0)
    sugarsG: float = Field(ge=0)
    sodiumMg: float = Field(ge=0)
    cholesterolMg: float = Field(ge=0)
    calciumMg: float = Field(ge=0)
    ironMg: float = Field(ge=0)
    magnesiumMg: float = Field(ge=0)
    potassiumMg: float = Field(ge=0)
    vitaminCMg: float = Field(ge=0)
    vitaminDMcg: float = Field(ge=0)


NUTRIENT_FIELDS = tuple(NutrientFacts.model_fields)
NUTRIENT_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={field: types.Schema(type=types.Type.NUMBER) for field in NUTRIENT_FIELDS},
    required=list(NUTRIENT_FIELDS),
)


class Ingredient(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    amount: float = Field(ge=0)
    unitImp: str = Field(default="", max_length=40)
    unitMet: str = Field(default="", max_length=40)
    metricFactor: float = Field(default=1, ge=0)
    key: str = Field(default="Other", max_length=80)
    nutrition: Optional[NutrientFacts] = None


class ExtractedIngredient(Ingredient):
    nutrition: NutrientFacts


class RecipeStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)
    tip: str = Field(default="", max_length=1000)


class RecipeData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    creator: str = Field(default="Instagram creator", max_length=120)
    reelUrl: str = Field(default="", max_length=500)
    category: str = Field(default="Other", max_length=60)
    mealType: Optional[Literal["Breakfast", "Lunch", "Dinner", "Snack", "Dessert", "Other"]] = None
    dietType: Optional[Literal["Vegetarian", "Non-vegetarian"]] = None
    prepTime: str = Field(default="Not specified", max_length=80)
    servings: float = Field(default=1, gt=0, le=1000)
    calories: str = Field(default="Not specified", max_length=60)
    sourceBadges: list[str] = Field(default_factory=list, max_length=5)
    summary: str = Field(default="", max_length=1000)
    ingredients: list[Ingredient] = Field(min_length=1, max_length=100)
    steps: list[RecipeStep] = Field(min_length=1, max_length=100)
    nutrition: Optional[NutrientFacts] = None


class RecipeCreate(RecipeData):
    pass


class NotesUpdate(BaseModel):
    notes: str = Field(max_length=10000)


class FavoriteUpdate(BaseModel):
    favorite: bool


class MealTrackerProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sex: Literal["male", "female", "unspecified"]
    age: int = Field(ge=18, le=100)
    weightKg: float = Field(gt=20, le=400)
    heightCm: float = Field(gt=100, le=250)
    activityLevel: Literal["sedentary", "light", "moderate", "active", "very_active"]
    goal: Literal["lose", "maintain", "gain"]


class MealIngredientInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    quantity: float = Field(gt=0, le=100000)
    unit: str = Field(min_length=1, max_length=40)


class MealCalorieEstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dishName: str = Field(min_length=1, max_length=200)
    ingredients: list[MealIngredientInput] = Field(min_length=1, max_length=50)


class MealCalorieEstimateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0)
    energyKcal: float = Field(ge=0)
    proteinG: float = Field(ge=0)
    carbohydratesG: float = Field(ge=0)
    totalFatG: float = Field(ge=0)
    fiberG: float = Field(ge=0)


class MealCalorieEstimates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ingredients: list[MealCalorieEstimateItem]


class TrackedIngredient(MealIngredientInput):
    calories: float = Field(ge=0)
    proteinG: float = Field(default=0, ge=0)
    carbohydratesG: float = Field(default=0, ge=0)
    totalFatG: float = Field(default=0, ge=0)
    fiberG: float = Field(default=0, ge=0)


class TrackedDish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=200)
    mealType: Literal["Breakfast", "Lunch", "Snacks", "Dinner"]
    ingredients: list[TrackedIngredient] = Field(min_length=1, max_length=50)
    totalKcal: float = Field(ge=0)


class MealLogUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dishes: list[TrackedDish] = Field(default_factory=list, max_length=100)
    waterMl: int = Field(default=0, ge=0, le=50000)


class PantryStockCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    quantity: float = Field(gt=0, le=1_000_000)
    unit: str = Field(min_length=1, max_length=40)
    category: Optional[str] = Field(default=None, max_length=60)
    shelfLifeDays: Optional[int] = Field(default=None, ge=0, le=3650)
    purchaseDate: Optional[date] = None


class MedicineSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    gapDays: int = Field(default=0, ge=0, le=365)
    timesPerDay: int = Field(default=1, ge=1, le=12)
    foodTiming: Literal["before", "after", "with", "anytime"]
    startDate: date
    dosageNote: str = Field(default="", max_length=500)


class MedicineDoseRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date


class SignupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class ExtractionRequest(BaseModel):
    url: str = Field(max_length=500)


class ExtractedRecipe(RecipeData):
    ingredients: list[ExtractedIngredient] = Field(min_length=1, max_length=100)
    mealType: Literal["Breakfast", "Lunch", "Dinner", "Snack", "Dessert", "Other"]
    dietType: Literal["Vegetarian", "Non-vegetarian"]


class NutritionEstimateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0)
    nutrition: NutrientFacts


class NutritionEstimates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ingredients: list[NutritionEstimateItem]


RECIPE_OUTPUT_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "title": types.Schema(type=types.Type.STRING),
        "creator": types.Schema(type=types.Type.STRING),
        "reelUrl": types.Schema(type=types.Type.STRING),
        "category": types.Schema(type=types.Type.STRING),
        "mealType": types.Schema(type=types.Type.STRING, enum=list(MEAL_TYPE_OPTIONS)),
        "dietType": types.Schema(type=types.Type.STRING, enum=list(DIET_TYPE_OPTIONS)),
        "prepTime": types.Schema(type=types.Type.STRING),
        "servings": types.Schema(type=types.Type.NUMBER),
        "calories": types.Schema(type=types.Type.STRING),
        "sourceBadges": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(type=types.Type.STRING),
        ),
        "summary": types.Schema(type=types.Type.STRING),
        "ingredients": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "name": types.Schema(type=types.Type.STRING),
                    "amount": types.Schema(type=types.Type.NUMBER),
                    "unitImp": types.Schema(type=types.Type.STRING),
                    "unitMet": types.Schema(type=types.Type.STRING),
                    "metricFactor": types.Schema(type=types.Type.NUMBER),
                    "key": types.Schema(type=types.Type.STRING),
                    "nutrition": NUTRIENT_SCHEMA,
                },
                required=["name", "amount", "unitImp", "unitMet", "metricFactor", "key", "nutrition"],
            ),
        ),
        "steps": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "text": types.Schema(type=types.Type.STRING),
                    "tip": types.Schema(type=types.Type.STRING),
                },
                required=["text", "tip"],
            ),
        ),
    },
    required=[
        "title",
        "creator",
        "reelUrl",
        "category",
        "mealType",
        "dietType",
        "prepTime",
        "servings",
        "calories",
        "sourceBadges",
        "summary",
        "ingredients",
        "steps",
    ],
)

NUTRITION_ESTIMATION_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "ingredients": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "index": types.Schema(type=types.Type.INTEGER),
                    "nutrition": NUTRIENT_SCHEMA,
                },
                required=["index", "nutrition"],
            ),
        ),
    },
    required=["ingredients"],
)

MEAL_CALORIE_ESTIMATION_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "ingredients": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "index": types.Schema(type=types.Type.INTEGER),
                    "energyKcal": types.Schema(type=types.Type.NUMBER),
                    "proteinG": types.Schema(type=types.Type.NUMBER),
                    "carbohydratesG": types.Schema(type=types.Type.NUMBER),
                    "totalFatG": types.Schema(type=types.Type.NUMBER),
                    "fiberG": types.Schema(type=types.Type.NUMBER),
                },
                required=[
                    "index",
                    "energyKcal",
                    "proteinG",
                    "carbohydratesG",
                    "totalFatG",
                    "fiberG",
                ],
            ),
        )
    },
    required=["ingredients"],
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def total_nutrients(ingredients: list[dict]) -> dict:
    return {
        field: round(
            sum(float(ingredient["nutrition"][field]) for ingredient in ingredients),
            2,
        )
        for field in NUTRIENT_FIELDS
    }


def infer_meal_type(recipe: dict) -> str:
    if recipe.get("mealType") in MEAL_TYPE_OPTIONS:
        return recipe["mealType"]
    text = " ".join(
        str(recipe.get(field, ""))
        for field in ("title", "category", "summary")
    ).lower()
    if re.search(r"\b(dessert|brownie|cake|cookie|pudding|ice cream|pastry|cupcake|cheesecake|fudge|tart)\b", text):
        return "Dessert"
    if re.search(r"\b(breakfast|brunch|shakshuka|pancake|waffle|oatmeal|omelet|omelette)\b", text):
        return "Breakfast"
    if re.search(r"\b(snack|appetizer|starter|chaat)\b", text):
        return "Snack"
    if re.search(r"\b(lunch|wrap|sandwich|salad|dal|curry|rice bowl)\b", text):
        return "Lunch"
    if re.search(r"\b(dinner|supper)\b", text):
        return "Dinner"
    return "Other"


def infer_diet_type(recipe: dict) -> str:
    if recipe.get("dietType") in DIET_TYPE_OPTIONS:
        return recipe["dietType"]
    ingredients = recipe.get("ingredients", [])
    text = " ".join(
        f"{item.get('name', '')} {item.get('key', '')}" for item in ingredients
    ).lower()
    if re.search(
        r"\b(chicken|turkey|duck|beef|pork|lamb|mutton|veal|bacon|ham|sausage|"
        r"fish|prawn|shrimp|crab|lobster|anchovy|meat|egg|eggs)\b",
        text,
    ):
        return "Non-vegetarian"
    return "Vegetarian"


def has_complete_nutrition(recipe: dict) -> bool:
    totals = recipe.get("nutrition")
    ingredients = recipe.get("ingredients", [])

    def has_facts(value: object) -> bool:
        return isinstance(value, dict) and all(
            isinstance(value.get(field), (int, float)) and value[field] >= 0
            for field in NUTRIENT_FIELDS
        )

    return bool(
        has_facts(totals)
        and ingredients
        and all(has_facts(item.get("nutrition")) for item in ingredients)
    )


def validate_reel_url(value: str) -> str:
    try:
        parsed = urlparse(value.strip())
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or host not in {"instagram.com", "www.instagram.com", "m.instagram.com"}
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise ValueError
        match = re.fullmatch(r"/reel/([A-Za-z0-9_-]+)/?", parsed.path)
        if not match:
            raise ValueError
        return f"https://www.instagram.com/reel/{match.group(1)}/"
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=422,
            detail="Enter a valid public Instagram Reel URL in the form instagram.com/reel/…",
        )


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        candidate = hashlib.scrypt(
            password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1
        )
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def create_token(user_id: str) -> str:
    expires = utc_now() + timedelta(days=SESSION_DAYS)
    return jwt.encode({"sub": user_id, "exp": expires}, JWT_SECRET, algorithm=JWT_ALGORITHM)


def set_session_cookie(response: Response, user_id: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        create_token(user_id),
        httponly=True,
        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
        samesite="lax",
        max_age=SESSION_DAYS * 24 * 60 * 60,
        path="/",
    )


def user_public(user: dict) -> dict:
    return {"id": str(user["id"]), "name": user["name"], "email": user["email"]}


def recipe_public(recipe: dict) -> dict:
    recipe = dict(recipe)
    recipe.pop("_id", None)
    recipe["id"] = str(recipe.get("id", ""))
    recipe["favorite"] = bool(recipe.get("favorite", False))
    recipe["mealType"] = infer_meal_type(recipe)
    recipe["dietType"] = infer_diet_type(recipe)
    if isinstance(recipe.get("createdAt"), datetime):
        recipe["createdAt"] = recipe["createdAt"].isoformat()
    return recipe


async def find_user_by_email(email: str) -> Optional[dict]:
    return await mongo_db.users.find_one({"email": email.lower()})


async def find_user_by_id(user_id: str) -> Optional[dict]:
    return await mongo_db.users.find_one({"id": user_id})


async def create_user(name: str, email: str, password_hash: str) -> dict:
    user = {"id": str(uuid.uuid4()), "name": name.strip(), "email": email.lower(), "password_hash": password_hash}
    await mongo_db.users.insert_one(user)
    return user


async def save_recipe(user_id: str, data: dict) -> dict:
    recipe = {
        "id": str(uuid.uuid4()),
        "userId": user_id,
        **data,
        "favorite": False,
        "notes": "",
        "createdAt": utc_now().isoformat(),
    }
    await mongo_db.recipes.insert_one(recipe)
    return recipe_public(recipe)


async def list_recipes(user_id: str) -> list[dict]:
    cursor = mongo_db.recipes.find({"userId": user_id}).sort("createdAt", -1)
    return [recipe_public(item) async for item in cursor]


async def find_recipe(user_id: str, recipe_id: str) -> Optional[dict]:
    recipe = await mongo_db.recipes.find_one({"id": recipe_id, "userId": user_id})
    return recipe_public(recipe) if recipe else None


async def update_recipe_notes(user_id: str, recipe_id: str, notes: str) -> bool:
    result = await mongo_db.recipes.update_one(
        {"id": recipe_id, "userId": user_id}, {"$set": {"notes": notes}}
    )
    return result.matched_count > 0


async def update_recipe_favorite(user_id: str, recipe_id: str, favorite: bool) -> bool:
    result = await mongo_db.recipes.update_one(
        {"id": recipe_id, "userId": user_id}, {"$set": {"favorite": favorite}}
    )
    return result.matched_count > 0


async def update_recipe_nutrition(
    user_id: str,
    recipe_id: str,
    ingredients: list[dict],
    nutrition: dict,
    meal_type: str,
    diet_type: str,
) -> bool:
    result = await mongo_db.recipes.update_one(
        {"id": recipe_id, "userId": user_id},
        {
            "$set": {
                "ingredients": ingredients,
                "nutrition": nutrition,
                "calories": f"{nutrition['energyKcal']:.0f} kcal",
                "mealType": meal_type,
                "dietType": diet_type,
            }
        },
    )
    return result.matched_count > 0


async def delete_recipe(user_id: str, recipe_id: str) -> bool:
    result = await mongo_db.recipes.delete_one({"id": recipe_id, "userId": user_id})
    return result.deleted_count > 0


async def authenticated_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Please sign in to access your cookbook.")
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            raise jwt.InvalidTokenError
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Your session expired. Please sign in again.")
    user = await find_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Your account could not be found. Please sign in again.")
    return user


@app.on_event("startup")
async def startup() -> None:
    global mongo_client, mongo_db
    if not MONGODB_URI:
        raise RuntimeError("MONGODB_URI is required to start ReelToTable.")
    mongo_client = AsyncMongoClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
    await mongo_client.admin.command("ping")
    mongo_db = mongo_client[os.getenv("MONGODB_DATABASE", "reeltotable")]
    await mongo_db.users.create_index([("email", ASCENDING)], unique=True)
    await mongo_db.recipes.create_index([("userId", ASCENDING), ("createdAt", ASCENDING)])
    await mongo_db.meal_logs.create_index([("userId", ASCENDING), ("date", ASCENDING)], unique=True)
    await mongo_db.pantry_batches.create_index(
        [("userId", ASCENDING), ("purchaseDate", ASCENDING), ("createdAt", ASCENDING)]
    )
    await mongo_db.pantry_batches.create_index(
        [("userId", ASCENDING), ("normalizedName", ASCENDING), ("unit", ASCENDING), ("remainingQuantity", ASCENDING)]
    )
    await mongo_db.pantry_deductions.create_index(
        [("userId", ASCENDING), ("date", ASCENDING), ("dishId", ASCENDING)], unique=True
    )
    await mongo_db.medicines.create_index(
        [("userId", ASCENDING), ("createdAt", ASCENDING)]
    )
    await mongo_db.medicine_dose_logs.create_index(
        [("userId", ASCENDING), ("medicineId", ASCENDING), ("date", ASCENDING)],
        unique=True,
    )


@app.on_event("shutdown")
async def shutdown() -> None:
    if mongo_client is not None:
        await mongo_client.close()


@app.get("/", include_in_schema=False)
async def home() -> FileResponse:
    return FileResponse(ROOT / "index.html")


@app.get("/manifest.json", include_in_schema=False)
async def manifest() -> FileResponse:
    return FileResponse(ROOT / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    return FileResponse(ROOT / "sw.js", media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/api/auth/signup")
async def signup(body: SignupRequest, response: Response) -> dict:
    try:
        user = await create_user(body.name, str(body.email), hash_password(body.password))
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    set_session_cookie(response, user["id"])
    return {"user": user_public(user)}


@app.post("/api/auth/login")
async def login(body: LoginRequest, response: Response) -> dict:
    user = await find_user_by_email(str(body.email))
    if not user or not verify_password(body.password, user.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    set_session_cookie(response, user["id"])
    return {"user": user_public(user)}


@app.post("/api/auth/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
        samesite="lax",
    )
    return {"ok": True}


@app.get("/api/auth/me")
async def who_am_i(user: dict = Depends(authenticated_user)) -> dict:
    return {"user": user_public(user)}


@app.get("/api/recipes")
async def get_recipes(user: dict = Depends(authenticated_user)) -> dict:
    return {"recipes": await list_recipes(user["id"])}


@app.post("/api/recipes", status_code=201)
async def create_recipe(body: RecipeCreate, user: dict = Depends(authenticated_user)) -> dict:
    data = body.model_dump()
    reel_url = data["reelUrl"].strip()
    data["reelUrl"] = validate_reel_url(reel_url) if reel_url else ""
    return {"recipe": await save_recipe(user["id"], data)}


@app.patch("/api/recipes/{recipe_id}/notes")
async def patch_notes(
    recipe_id: str, body: NotesUpdate, user: dict = Depends(authenticated_user)
) -> dict:
    if not await update_recipe_notes(user["id"], recipe_id, body.notes):
        raise HTTPException(status_code=404, detail="Recipe not found.")
    return {"ok": True, "notes": body.notes}


@app.patch("/api/recipes/{recipe_id}/favorite")
async def patch_favorite(
    recipe_id: str, body: FavoriteUpdate, user: dict = Depends(authenticated_user)
) -> dict:
    if not await update_recipe_favorite(user["id"], recipe_id, body.favorite):
        raise HTTPException(status_code=404, detail="Recipe not found.")
    return {"ok": True, "favorite": body.favorite}


async def estimate_saved_recipe_nutrition(recipe: dict) -> dict:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Nutrition estimates require GEMINI_API_KEY.")
    ingredients = recipe.get("ingredients", [])
    prompt = (
        "Estimate the nutrients for every ingredient in this recipe. Each returned estimate must be for the "
        "entire quantity and unit shown, not per 100 g. Use amount and unitImp as the primary quantity; unitMet "
        "is an equivalent conversion, not an additional amount. Preserve the exact input order and use each zero-based "
        "index exactly once. Use realistic nutrition estimates; use 0 for nutrients not present or amounts that "
        "are unknown. Return all requested fields as non-negative numbers. These are approximate food estimates.\n\n"
        f"Recipe servings: {recipe.get('servings', 1)}\n"
        f"Ingredients: {json.dumps([{key: item.get(key) for key in ('name', 'amount', 'unitImp', 'unitMet')} for item in ingredients], ensure_ascii=False)}"
    )
    client = genai.Client(api_key=api_key)
    try:
        result = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=NUTRITION_ESTIMATION_SCHEMA,
            ),
        )
        parsed = result.parsed
        if isinstance(parsed, NutritionEstimates):
            estimates = parsed
        elif parsed is not None:
            estimates = NutritionEstimates.model_validate(parsed)
        else:
            estimates = NutritionEstimates.model_validate_json(result.text)
        if sorted(item.index for item in estimates.ingredients) != list(range(len(ingredients))):
            raise ValueError("Gemini returned an incomplete nutrition estimate.")
        for item in estimates.ingredients:
            ingredients[item.index]["nutrition"] = item.nutrition.model_dump()
        recipe["nutrition"] = total_nutrients(ingredients)
        recipe["calories"] = f"{recipe['nutrition']['energyKcal']:.0f} kcal"
        return recipe
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Saved recipe nutrition estimation failed")
        raise HTTPException(status_code=502, detail="Could not estimate nutrition for this recipe.") from exc


@app.post("/api/recipes/{recipe_id}/nutrition")
async def calculate_saved_recipe_nutrition(
    recipe_id: str, user: dict = Depends(authenticated_user)
) -> dict:
    recipe = await find_recipe(user["id"], recipe_id)
    if not recipe:
        raise HTTPException(status_code=404, detail="Recipe not found.")
    if has_complete_nutrition(recipe):
        return {"recipe": recipe}
    recipe = await estimate_saved_recipe_nutrition(recipe)
    if not await update_recipe_nutrition(
        user["id"],
        recipe_id,
        recipe["ingredients"],
        recipe["nutrition"],
        recipe["mealType"],
        recipe["dietType"],
    ):
        raise HTTPException(status_code=404, detail="Recipe not found.")
    return {"recipe": recipe}


@app.delete("/api/recipes/{recipe_id}")
async def remove_recipe(recipe_id: str, user: dict = Depends(authenticated_user)) -> dict:
    if not await delete_recipe(user["id"], recipe_id):
        raise HTTPException(status_code=404, detail="Recipe not found.")
    return {"ok": True}


def calorie_target(profile: dict) -> dict:
    sex_adjustment = {"male": 5, "female": -161, "unspecified": -78}
    activity_factors = {
        "sedentary": 1.2,
        "light": 1.375,
        "moderate": 1.55,
        "active": 1.725,
        "very_active": 1.9,
    }
    bmr = (
        10 * profile["weightKg"]
        + 6.25 * profile["heightCm"]
        - 5 * profile["age"]
        + sex_adjustment[profile["sex"]]
    )
    maintenance = bmr * activity_factors[profile["activityLevel"]]
    goal_adjustments = {"lose": -300, "maintain": 0, "gain": 300}
    target = max(bmr, maintenance + goal_adjustments[profile["goal"]])
    if profile["goal"] == "lose":
        protein_factor = 2.0
    elif profile["activityLevel"] == "sedentary" and profile["goal"] == "maintain":
        protein_factor = 0.8
    else:
        protein_factor = 1.8
    protein_g = profile["weightKg"] * protein_factor
    fat_g = target * 0.275 / 9
    carbs_g = max(0, (target - protein_g * 4 - fat_g * 9) / 4)
    return {
        "bmrKcal": round(bmr),
        "maintenanceKcal": round(maintenance),
        "targetKcal": round(target),
        "nutritionTargets": {
            "proteinG": round(protein_g, 1),
            "totalFatG": round(fat_g, 1),
            "carbohydratesG": round(carbs_g, 1),
            "fiberG": round(target * 14 / 1000, 1),
            "waterMl": round(profile["weightKg"] * 32.5),
        },
    }


def validate_meal_date(meal_date: str) -> str:
    try:
        parsed = date.fromisoformat(meal_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Date must use YYYY-MM-DD format.") from exc
    if parsed.isoformat() != meal_date:
        raise HTTPException(status_code=422, detail="Date must use YYYY-MM-DD format.")
    return meal_date


@app.get("/api/meal-tracker/profile")
async def get_meal_tracker_profile(user: dict = Depends(authenticated_user)) -> dict:
    profile = user.get("meal_tracker_profile")
    if profile is None:
        return {"profile": None, "calorieGoal": None}
    profile = MealTrackerProfile.model_validate(profile).model_dump()
    return {"profile": profile, "calorieGoal": calorie_target(profile)}


@app.put("/api/meal-tracker/profile")
async def save_meal_tracker_profile(
    body: MealTrackerProfile, user: dict = Depends(authenticated_user)
) -> dict:
    profile = body.model_dump()
    await mongo_db.users.update_one(
        {"id": user["id"]}, {"$set": {"meal_tracker_profile": profile}}
    )
    return {"profile": profile, "calorieGoal": calorie_target(profile)}


@app.post("/api/meal-tracker/estimate")
async def estimate_meal_calories(
    body: MealCalorieEstimateRequest, user: dict = Depends(authenticated_user)
) -> dict:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Calorie estimates require GEMINI_API_KEY.")

    prompt = (
        "Estimate nutrition for each listed ingredient quantity for the named dish. Each estimate must "
        "cover exactly the quantity and unit provided. Return energyKcal, proteinG, carbohydratesG, "
        "totalFatG, and fiberG as non-negative numbers. Return every zero-based input index exactly once, "
        "in any order. Treat volume, mass, and count units realistically; do not estimate the whole recipe "
        "for each ingredient. These estimates are approximate; use reasonable food averages when exact "
        "brand or preparation details are unavailable.\n\n"
        f"Dish: {body.dishName}\n"
        f"Ingredients: {json.dumps([item.model_dump() for item in body.ingredients], ensure_ascii=False)}"
    )
    client = genai.Client(api_key=api_key)
    try:
        result = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=MEAL_CALORIE_ESTIMATION_SCHEMA,
            ),
        )
        parsed = result.parsed
        if isinstance(parsed, MealCalorieEstimates):
            estimates = parsed
        elif parsed is not None:
            estimates = MealCalorieEstimates.model_validate(parsed)
        else:
            estimates = MealCalorieEstimates.model_validate_json(result.text)
        if sorted(item.index for item in estimates.ingredients) != list(range(len(body.ingredients))):
            raise ValueError("Gemini returned an incomplete calorie estimate.")
        return {
            "ingredients": [
                {
                    "index": item.index,
                    "calories": item.energyKcal,
                    "proteinG": item.proteinG,
                    "carbohydratesG": item.carbohydratesG,
                    "totalFatG": item.totalFatG,
                    "fiberG": item.fiberG,
                }
                for item in estimates.ingredients
            ]
        }
    except Exception as exc:
        logger.exception("Meal calorie estimation failed")
        raise HTTPException(status_code=502, detail="Could not estimate nutrition for this dish.") from exc


def normalize_pantry_item_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = re.sub(r"\([^)]*\)", " ", value).encode("ascii", "ignore").decode("ascii")
    words = re.sub(r"&", " and ", value).casefold()
    words = re.sub(r"[^a-z0-9]+", " ", words).split()
    normalized = []
    for word in words:
        if word.isdigit() or word in PANTRY_PREPARATION_WORDS:
            continue
        word = PANTRY_NAME_ALIASES.get(word, word)
        if word == "leaves":
            word = "leaf"
        elif word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif re.search(r"(ches|shes|xes|zes)$", word):
            word = word[:-2]
        elif word.endswith("oes") and len(word) > 4:
            word = word[:-2]
        elif word.endswith("s") and len(word) > 3 and not re.search(r"(ss|us|is)$", word):
            word = word[:-1]
        if word == "clove":
            continue
        normalized.append(PANTRY_NAME_ALIASES.get(word, word))
    return " ".join(normalized)


def normalize_pantry_quantity(quantity: float, unit: str) -> tuple[float, str]:
    unit_key = unicodedata.normalize("NFKC", unit).casefold().strip()
    compact_unit = re.sub(r"[\s.]+", "", unit_key)
    mass_units = {
        "g": (1, "g"), "gram": (1, "g"), "grams": (1, "g"),
        "kg": (1000, "g"), "kilogram": (1000, "g"), "kilograms": (1000, "g"), "kgs": (1000, "g"),
        "mg": (0.001, "g"), "milligram": (0.001, "g"), "milligrams": (0.001, "g"),
    }
    volume_units = {
        "ml": (1, "ml"), "milliliter": (1, "ml"), "milliliters": (1, "ml"),
        "millilitre": (1, "ml"), "millilitres": (1, "ml"),
        "l": (1000, "ml"), "liter": (1000, "ml"), "liters": (1000, "ml"),
        "litre": (1000, "ml"), "litres": (1000, "ml"),
    }
    piece_units = {
        "pc": "pcs", "pcs": "pcs", "piece": "pcs", "pieces": "pcs", "each": "pcs",
        "clove": "pcs", "cloves": "pcs", "large": "pcs", "medium": "pcs", "small": "pcs",
        "slice": "pcs", "slices": "pcs",
    }
    if compact_unit in mass_units:
        factor, normalized_unit = mass_units[compact_unit]
        return round(quantity * factor, 6), normalized_unit
    if compact_unit in volume_units:
        factor, normalized_unit = volume_units[compact_unit]
        return round(quantity * factor, 6), normalized_unit
    if compact_unit in piece_units:
        return round(quantity, 6), piece_units[compact_unit]
    return round(quantity, 6), unit_key


def pantry_dish_signature(dish: dict) -> tuple:
    ingredients = []
    for ingredient in dish.get("ingredients", []):
        quantity, unit = normalize_pantry_quantity(
            float(ingredient["quantity"]), ingredient["unit"]
        )
        ingredients.append(
            (normalize_pantry_item_name(ingredient["name"]), quantity, unit)
        )
    return tuple(sorted(ingredients))


def pantry_stock_public(item: dict) -> dict:
    fields = (
        "id", "date", "purchaseDate", "name", "quantity", "unit",
        "remainingQuantity", "category", "shelfLifeDays", "expiresOn", "createdAt",
    )
    return {field: item[field] for field in fields if field in item}


async def pantry_snapshot(user_id: str, stock_date: str) -> dict:
    today_cursor = mongo_db.pantry_batches.find(
        {"userId": user_id, "purchaseDate": stock_date}
    ).sort("createdAt", -1)
    today_items = [pantry_stock_public(item) async for item in today_cursor]

    available_cursor = mongo_db.pantry_batches.find(
        {"userId": user_id, "remainingQuantity": {"$gt": 0}}
    ).sort([("purchaseDate", 1), ("createdAt", 1)])
    grouped = {}
    async for batch in available_cursor:
        key = (batch["normalizedName"], batch["unit"])
        item = grouped.get(key)
        if item is None:
            item = {
                "name": batch["name"],
                "unit": batch["unit"],
                "quantity": 0.0,
                "category": batch.get("category"),
                "expiresOn": batch.get("expiresOn"),
                "batchCount": 0,
            }
            grouped[key] = item
        item["quantity"] += float(batch["remainingQuantity"])
        item["batchCount"] += 1
        if not item["category"] and batch.get("category"):
            item["category"] = batch["category"]
        expires_on = batch.get("expiresOn")
        if expires_on and (not item["expiresOn"] or expires_on < item["expiresOn"]):
            item["expiresOn"] = expires_on

    pantry_items = sorted(
        grouped.values(), key=lambda item: item["name"].casefold()
    )
    for item in pantry_items:
        item["quantity"] = round(item["quantity"], 6)
    return {
        "date": stock_date,
        "todayItems": today_items,
        "pantryItems": pantry_items,
    }


async def restore_pantry_dish(
    user_id: str, meal_date: str, dish_id: str, session
) -> None:
    ledger = await mongo_db.pantry_deductions.find_one(
        {"userId": user_id, "date": meal_date, "dishId": dish_id},
        session=session,
    )
    if not ledger:
        return
    for ingredient in ledger.get("ingredients", []):
        for allocation in ingredient.get("allocations", []):
            result = await mongo_db.pantry_batches.update_one(
                {"id": allocation["batchId"], "userId": user_id},
                {"$inc": {"remainingQuantity": allocation["quantity"]}},
                session=session,
            )
            if result.matched_count != 1:
                raise RuntimeError("Pantry batch referenced by a meal deduction is missing.")
    await mongo_db.pantry_deductions.delete_one(
        {"userId": user_id, "date": meal_date, "dishId": dish_id},
        session=session,
    )


async def deduct_pantry_dish(
    user_id: str, meal_date: str, dish: dict, session, created_at: str
) -> list[dict]:
    ledger_ingredients = []
    shortages = []
    for ingredient in dish["ingredients"]:
        normalized_name = normalize_pantry_item_name(ingredient["name"])
        requested, unit = normalize_pantry_quantity(
            float(ingredient["quantity"]), ingredient["unit"]
        )
        remaining = requested
        allocations = []
        cursor = mongo_db.pantry_batches.find(
            {
                "userId": user_id,
                "normalizedName": normalized_name,
                "unit": unit,
                "purchaseDate": {"$lte": meal_date},
                "remainingQuantity": {"$gt": 0},
            },
            session=session,
        ).sort([("purchaseDate", 1), ("createdAt", 1)])
        async for batch in cursor:
            if remaining <= 0.000001:
                break
            available = float(batch["remainingQuantity"])
            used = round(min(available, remaining), 6)
            if used <= 0:
                continue
            result = await mongo_db.pantry_batches.update_one(
                {
                    "_id": batch["_id"],
                    "userId": user_id,
                    "remainingQuantity": {"$gte": used},
                },
                {"$inc": {"remainingQuantity": -used}},
                session=session,
            )
            if result.matched_count:
                allocations.append({"batchId": batch["id"], "quantity": used})
                remaining = round(max(0, remaining - used), 6)
        ledger_ingredients.append(
            {
                "name": ingredient["name"],
                "normalizedName": normalized_name,
                "quantity": requested,
                "unit": unit,
                "allocations": allocations,
            }
        )
        if remaining > 0.000001:
            shortages.append(
                {"name": ingredient["name"], "quantity": remaining, "unit": unit}
            )

    await mongo_db.pantry_deductions.insert_one(
        {
            "userId": user_id,
            "date": meal_date,
            "dishId": dish["id"],
            "dishName": dish["name"],
            "ingredients": ledger_ingredients,
            "createdAt": created_at,
        },
        session=session,
    )
    return shortages


@app.get("/api/pantry")
async def get_pantry(
    stock_date: Optional[str] = Query(default=None, alias="date"),
    user: dict = Depends(authenticated_user),
) -> dict:
    stock_date = validate_meal_date(stock_date or date.today().isoformat())
    return await pantry_snapshot(user["id"], stock_date)


@app.post("/api/pantry", status_code=201)
async def add_pantry_stock(
    body: PantryStockCreate, user: dict = Depends(authenticated_user)
) -> dict:
    name = body.name.strip()
    normalized_name = normalize_pantry_item_name(name)
    if not normalized_name:
        raise HTTPException(status_code=422, detail="Enter a valid pantry item name.")
    unit_text = body.unit.strip()
    if not unit_text:
        raise HTTPException(status_code=422, detail="Enter a unit for the pantry quantity.")
    quantity, unit = normalize_pantry_quantity(body.quantity, unit_text)
    purchase_date = body.purchaseDate or date.today()
    stock_date = purchase_date.isoformat()
    shelf_life = body.shelfLifeDays
    expires_on = (
        purchase_date + timedelta(days=shelf_life)
    ).isoformat() if shelf_life is not None else None
    category = body.category.strip() or None if body.category else None
    item = {
        "id": str(uuid.uuid4()),
        "userId": user["id"],
        "date": stock_date,
        "purchaseDate": stock_date,
        "name": name,
        "normalizedName": normalized_name,
        "quantity": quantity,
        "unit": unit,
        "originalQuantity": body.quantity,
        "originalUnit": unit_text,
        "remainingQuantity": quantity,
        "category": category,
        "shelfLifeDays": shelf_life,
        "expiresOn": expires_on,
        "createdAt": utc_now().isoformat(),
    }
    await mongo_db.pantry_batches.insert_one(item)
    return {"item": pantry_stock_public(item)}


@app.delete("/api/pantry/{batch_id}")
async def delete_pantry_stock(
    batch_id: str, user: dict = Depends(authenticated_user)
) -> dict:
    user_id = user["id"]

    async def remove_batch(session) -> bool:
        batch = await mongo_db.pantry_batches.find_one(
            {"id": batch_id, "userId": user_id}, session=session
        )
        if not batch:
            return False

        await mongo_db.pantry_deductions.update_many(
            {
                "userId": user_id,
                "ingredients.allocations.batchId": batch_id,
            },
            {"$pull": {"ingredients.$[].allocations": {"batchId": batch_id}}},
            session=session,
        )
        result = await mongo_db.pantry_batches.delete_one(
            {"id": batch_id, "userId": user_id}, session=session
        )
        return result.deleted_count == 1

    try:
        async with mongo_client.start_session() as session:
            deleted = await session.with_transaction(remove_batch)
    except OperationFailure as error:
        if error.code in {20, 303}:
            raise HTTPException(
                status_code=503,
                detail="Deleting pantry stock requires MongoDB transactions. Use MongoDB Atlas or another replica set.",
            ) from error
        raise
    if not deleted:
        raise HTTPException(status_code=404, detail="This pantry item was not found.")
    return {"deleted": True, "id": batch_id}


def medicine_schedule_dates(medicine: dict, target_date: date) -> tuple[bool, date]:
    start_date = date.fromisoformat(medicine["startDate"])
    gap_days = int(medicine["gapDays"])
    interval_days = gap_days + 1
    if target_date < start_date:
        return False, start_date
    elapsed_days = (target_date - start_date).days
    days_from_start_to_next_dose = (
        (elapsed_days + interval_days - 1) // interval_days
    ) * interval_days
    next_due = start_date + timedelta(days=days_from_start_to_next_dose)
    return elapsed_days % interval_days == 0, next_due


def medicine_public(medicine: dict, target_date: date) -> dict:
    is_due_today, next_due_date = medicine_schedule_dates(medicine, target_date)
    return {
        "id": medicine["id"],
        "name": medicine["name"],
        "gapDays": medicine["gapDays"],
        "timesPerDay": medicine["timesPerDay"],
        "foodTiming": medicine["foodTiming"],
        "startDate": medicine["startDate"],
        "dosageNote": medicine.get("dosageNote", ""),
        "isDueToday": is_due_today,
        "nextDueDate": next_due_date.isoformat(),
    }


@app.get("/api/medicines")
async def get_medicines(
    medicine_date: Optional[str] = Query(default=None, alias="date"),
    user: dict = Depends(authenticated_user),
) -> dict:
    medicine_date = validate_meal_date(medicine_date or date.today().isoformat())
    target_date = date.fromisoformat(medicine_date)
    cursor = mongo_db.medicines.find({"userId": user["id"]}).sort("createdAt", -1)
    schedules = [medicine async for medicine in cursor]
    dose_logs_cursor = mongo_db.medicine_dose_logs.find(
        {"userId": user["id"], "date": medicine_date}
    )
    doses_taken_by_medicine = {
        log["medicineId"]: int(log["dosesTaken"])
        async for log in dose_logs_cursor
    }
    medicines = [medicine_public(medicine, target_date) for medicine in schedules]
    today_checklist = []
    total_doses = 0
    completed_doses = 0
    for medicine in medicines:
        if not medicine["isDueToday"]:
            continue
        doses_taken = min(
            doses_taken_by_medicine.get(medicine["id"], 0),
            medicine["timesPerDay"],
        )
        item = {**medicine, "dosesTaken": doses_taken}
        today_checklist.append(item)
        total_doses += medicine["timesPerDay"]
        completed_doses += doses_taken
    return {
        "date": medicine_date,
        "medicines": medicines,
        "todayChecklist": today_checklist,
        "completedDoses": completed_doses,
        "totalDoses": total_doses,
    }


@app.post("/api/medicines", status_code=201)
async def create_medicine(
    body: MedicineSchedule, user: dict = Depends(authenticated_user)
) -> dict:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter a medicine name.")
    now = utc_now().isoformat()
    medicine = {
        "id": str(uuid.uuid4()),
        "userId": user["id"],
        **body.model_dump(exclude={"name"}),
        "name": name,
        "startDate": body.startDate.isoformat(),
        "createdAt": now,
        "updatedAt": now,
    }
    await mongo_db.medicines.insert_one(medicine)
    return {"medicine": medicine_public(medicine, date.today())}


@app.patch("/api/medicines/{medicine_id}")
async def update_medicine(
    medicine_id: str,
    body: MedicineSchedule,
    user: dict = Depends(authenticated_user),
) -> dict:
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter a medicine name.")
    values = body.model_dump(exclude={"name"})
    values["name"] = name
    values["startDate"] = body.startDate.isoformat()
    values["updatedAt"] = utc_now().isoformat()
    result = await mongo_db.medicines.update_one(
        {"id": medicine_id, "userId": user["id"]},
        {"$set": values},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=404, detail="This medicine was not found.")
    medicine = await mongo_db.medicines.find_one(
        {"id": medicine_id, "userId": user["id"]}
    )
    return {"medicine": medicine_public(medicine, date.today())}


@app.delete("/api/medicines/{medicine_id}")
async def delete_medicine(
    medicine_id: str, user: dict = Depends(authenticated_user)
) -> dict:
    async def remove_medicine(session) -> bool:
        result = await mongo_db.medicines.delete_one(
            {"id": medicine_id, "userId": user["id"]}, session=session
        )
        if result.deleted_count != 1:
            return False
        await mongo_db.medicine_dose_logs.delete_many(
            {"medicineId": medicine_id, "userId": user["id"]},
            session=session,
        )
        return True

    try:
        async with mongo_client.start_session() as session:
            deleted = await session.with_transaction(remove_medicine)
    except OperationFailure as error:
        if error.code in {20, 303}:
            raise HTTPException(
                status_code=503,
                detail="Deleting a medicine requires MongoDB transactions. Use MongoDB Atlas or another replica set.",
            ) from error
        raise
    if not deleted:
        raise HTTPException(status_code=404, detail="This medicine was not found.")
    return {"deleted": True, "id": medicine_id}


@app.post("/api/medicines/{medicine_id}/doses")
async def record_medicine_dose(
    medicine_id: str,
    body: MedicineDoseRecord,
    user: dict = Depends(authenticated_user),
) -> dict:
    medicine_date = body.date.isoformat()
    medicine = await mongo_db.medicines.find_one(
        {"id": medicine_id, "userId": user["id"]}
    )
    if not medicine:
        raise HTTPException(status_code=404, detail="This medicine was not found.")
    is_due_today, _ = medicine_schedule_dates(medicine, body.date)
    if not is_due_today:
        raise HTTPException(
            status_code=409,
            detail="This medicine is not scheduled for the selected date.",
        )

    log_query = {
        "userId": user["id"],
        "medicineId": medicine_id,
        "date": medicine_date,
    }
    dose_limit = int(medicine["timesPerDay"])
    now = utc_now().isoformat()
    existing_log = await mongo_db.medicine_dose_logs.find_one(log_query)
    if existing_log is None:
        try:
            await mongo_db.medicine_dose_logs.insert_one(
                {
                    **log_query,
                    "dosesTaken": 1,
                    "createdAt": now,
                    "updatedAt": now,
                }
            )
            return {
                "medicineId": medicine_id,
                "date": medicine_date,
                "dosesTaken": 1,
                "timesPerDay": dose_limit,
                "complete": dose_limit == 1,
            }
        except DuplicateKeyError:
            existing_log = await mongo_db.medicine_dose_logs.find_one(log_query)

    if existing_log is not None and int(existing_log["dosesTaken"]) < dose_limit:
        result = await mongo_db.medicine_dose_logs.update_one(
            {**log_query, "dosesTaken": {"$lt": dose_limit}},
            {"$inc": {"dosesTaken": 1}, "$set": {"updatedAt": now}},
        )
        if result.matched_count != 1:
            existing_log = await mongo_db.medicine_dose_logs.find_one(log_query)
            if existing_log is None or int(existing_log["dosesTaken"]) < dose_limit:
                raise HTTPException(
                    status_code=409,
                    detail="Could not record this dose. Please try again.",
                )
    elif existing_log is None:
        raise HTTPException(
            status_code=409,
            detail="Could not record this dose. Please try again.",
        )
    current_log = await mongo_db.medicine_dose_logs.find_one(log_query)
    doses_taken = min(int(current_log["dosesTaken"]), dose_limit)
    return {
        "medicineId": medicine_id,
        "date": medicine_date,
        "dosesTaken": doses_taken,
        "timesPerDay": dose_limit,
        "complete": doses_taken >= dose_limit,
    }


def calories_for_meal_log(meal_log: dict) -> float:
    return round(
        sum(
            float(
                dish.get(
                    "totalKcal",
                    sum(float(item.get("calories", 0)) for item in dish.get("ingredients", [])),
                )
            )
            for dish in meal_log.get("dishes", [])
        ),
        1,
    )


def calorie_goal_status(consumed: float, target: Optional[float]) -> Optional[str]:
    if consumed <= 0 or target is None:
        return None
    return "met" if consumed <= target else "over"


def medicine_progress_for_date(
    target_date: date, schedules: list[dict], dose_logs: dict[str, int]
) -> dict:
    total_doses = 0
    doses_taken = 0
    due_medicines = []
    for medicine in schedules:
        is_due, _ = medicine_schedule_dates(medicine, target_date)
        if not is_due:
            continue
        medicine_doses = int(medicine["timesPerDay"])
        taken = min(dose_logs.get(medicine["id"], 0), medicine_doses)
        total_doses += medicine_doses
        doses_taken += taken
        due_medicines.append(
            {
                **medicine_public(medicine, target_date),
                "dosesTaken": taken,
            }
        )
    if not total_doses:
        status = None
    elif doses_taken >= total_doses:
        status = "complete"
    elif doses_taken:
        status = "in_progress"
    else:
        status = "missed"
    return {
        "status": status,
        "dosesTaken": doses_taken,
        "totalDoses": total_doses,
        "medicines": due_medicines,
    }


@app.get("/api/history/month")
async def get_history_month(
    month: str = Query(pattern=r"^\d{4}-\d{2}$"),
    today: Optional[str] = None,
    user: dict = Depends(authenticated_user),
) -> dict:
    try:
        year, month_number = (int(value) for value in month.split("-", maxsplit=1))
        month_start = date(year, month_number, 1)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Month must use YYYY-MM format.") from exc
    today_date = date.fromisoformat(validate_meal_date(today or date.today().isoformat()))
    month_end = date(year, month_number, calendar.monthrange(year, month_number)[1])
    start_text = month_start.isoformat()
    end_text = month_end.isoformat()
    user_id = user["id"]

    meal_cursor = mongo_db.meal_logs.find(
        {"userId": user_id, "date": {"$gte": start_text, "$lte": end_text}}
    )
    meal_logs = {item["date"]: item async for item in meal_cursor}

    grocery_cursor = mongo_db.pantry_batches.find(
        {
            "userId": user_id,
            "purchaseDate": {"$gte": start_text, "$lte": end_text},
        },
        {"purchaseDate": 1},
    )
    grocery_counts: dict[str, int] = {}
    async for item in grocery_cursor:
        purchase_date = item["purchaseDate"]
        grocery_counts[purchase_date] = grocery_counts.get(purchase_date, 0) + 1

    medicine_cursor = mongo_db.medicines.find({"userId": user_id})
    schedules = [item async for item in medicine_cursor]
    dose_cursor = mongo_db.medicine_dose_logs.find(
        {"userId": user_id, "date": {"$gte": start_text, "$lte": end_text}}
    )
    doses_by_day: dict[str, dict[str, int]] = {}
    async for item in dose_cursor:
        day_logs = doses_by_day.setdefault(item["date"], {})
        day_logs[item["medicineId"]] = int(item["dosesTaken"])

    profile = user.get("meal_tracker_profile")
    current_goal = calorie_target(profile) if profile else None
    days = {}
    for day_number in range(1, month_end.day + 1):
        target_date = date(year, month_number, day_number)
        day_text = target_date.isoformat()
        meal_log = meal_logs.get(day_text)
        consumed = calories_for_meal_log(meal_log) if meal_log else 0
        target_kcal = (
            meal_log.get("calorieGoalKcal") if meal_log else None
        ) or (current_goal["targetKcal"] if current_goal else None)
        calorie_status = calorie_goal_status(consumed, target_kcal)
        medicine_progress = medicine_progress_for_date(
            target_date, schedules, doses_by_day.get(day_text, {})
        )
        if (
            medicine_progress["status"] == "missed"
            and target_date >= today_date
        ):
            medicine_progress["status"] = None
        days[day_text] = {
            "calorieStatus": calorie_status,
            "groceryCount": grocery_counts.get(day_text, 0),
            "medicineStatus": medicine_progress["status"],
        }
    return {"month": month, "days": days}


@app.get("/api/history/day/{history_date}")
async def get_history_day(
    history_date: str,
    today: Optional[str] = None,
    user: dict = Depends(authenticated_user),
) -> dict:
    history_date = validate_meal_date(history_date)
    target_date = date.fromisoformat(history_date)
    today_date = date.fromisoformat(validate_meal_date(today or date.today().isoformat()))
    user_id = user["id"]
    meal_log = await mongo_db.meal_logs.find_one(
        {"userId": user_id, "date": history_date},
        {"_id": 0},
    ) or {"date": history_date, "dishes": [], "waterMl": 0}
    profile = user.get("meal_tracker_profile")
    current_goal = calorie_target(profile) if profile else None
    calorie_goal_kcal = meal_log.get("calorieGoalKcal") or (
        current_goal["targetKcal"] if current_goal else None
    )
    nutrition_targets = meal_log.get("nutritionTargets") or (
        current_goal["nutritionTargets"] if current_goal else None
    )
    dishes = meal_log.get("dishes", [])
    macros = {
        "proteinG": 0.0,
        "carbohydratesG": 0.0,
        "totalFatG": 0.0,
        "fiberG": 0.0,
    }
    for dish in dishes:
        for ingredient in dish.get("ingredients", []):
            for field in macros:
                macros[field] += float(ingredient.get(field, 0))
    for field in macros:
        macros[field] = round(macros[field], 1)
    calories_consumed = calories_for_meal_log(meal_log)
    calorie_difference = (
        round(calorie_goal_kcal - calories_consumed, 1)
        if calorie_goal_kcal is not None
        else None
    )

    grocery_cursor = mongo_db.pantry_batches.find(
        {"userId": user_id, "purchaseDate": history_date}
    ).sort("createdAt", -1)
    groceries = [pantry_stock_public(item) async for item in grocery_cursor]

    schedules_cursor = mongo_db.medicines.find({"userId": user_id})
    schedules = [item async for item in schedules_cursor]
    dose_cursor = mongo_db.medicine_dose_logs.find(
        {"userId": user_id, "date": history_date}
    )
    doses_by_medicine = {
        item["medicineId"]: int(item["dosesTaken"])
        async for item in dose_cursor
    }
    medicine_progress = medicine_progress_for_date(
        target_date, schedules, doses_by_medicine
    )
    if (
        medicine_progress["status"] == "missed"
        and target_date >= today_date
    ):
        medicine_progress["status"] = None

    return {
        "date": history_date,
        "mealLog": {
            "dishes": dishes,
            "dishCount": len(dishes),
            "caloriesConsumed": calories_consumed,
            "calorieGoalKcal": calorie_goal_kcal,
            "calorieDifference": calorie_difference,
            "waterMl": int(meal_log.get("waterMl", 0)),
            "waterTargetMl": nutrition_targets.get("waterMl") if nutrition_targets else None,
            "macros": macros,
            "nutritionTargets": nutrition_targets,
        },
        "groceries": groceries,
        "medicineSummary": medicine_progress,
    }


@app.get("/api/meal-tracker/daily/{meal_date}")
async def get_meal_log(
    meal_date: str, user: dict = Depends(authenticated_user)
) -> dict:
    meal_date = validate_meal_date(meal_date)
    log = await mongo_db.meal_logs.find_one(
        {"userId": user["id"], "date": meal_date}, {"_id": 0}
    )
    if not log:
        return {"date": meal_date, "dishes": [], "waterMl": 0}
    return {
        "date": meal_date,
        "dishes": log.get("dishes", []),
        "waterMl": log.get("waterMl", 0),
    }


@app.put("/api/meal-tracker/daily/{meal_date}")
async def save_meal_log(
    meal_date: str, body: MealLogUpdate, user: dict = Depends(authenticated_user)
) -> dict:
    meal_date = validate_meal_date(meal_date)
    if len({dish.id for dish in body.dishes}) != len(body.dishes):
        raise HTTPException(status_code=422, detail="Each meal dish must have a unique ID.")
    dishes = []
    for dish in body.dishes:
        saved = dish.model_dump()
        saved["totalKcal"] = sum(ingredient["calories"] for ingredient in saved["ingredients"])
        dishes.append(saved)
    now = utc_now().isoformat()
    user_id = user["id"]
    daily_calorie_goal = (
        calorie_target(user["meal_tracker_profile"])
        if user.get("meal_tracker_profile")
        else None
    )

    async def reconcile_meal_and_pantry(session) -> list[dict]:
        existing_log = await mongo_db.meal_logs.find_one(
            {"userId": user_id, "date": meal_date}, session=session
        )
        old_dishes = {
            dish["id"]: dish for dish in (existing_log or {}).get("dishes", [])
        }
        new_dishes = {dish["id"]: dish for dish in dishes}
        for dish_id, old_dish in old_dishes.items():
            new_dish = new_dishes.get(dish_id)
            if new_dish is None or pantry_dish_signature(old_dish) != pantry_dish_signature(new_dish):
                await restore_pantry_dish(user_id, meal_date, dish_id, session)

        shortages = []
        for dish_id, new_dish in new_dishes.items():
            old_dish = old_dishes.get(dish_id)
            if old_dish is not None and pantry_dish_signature(old_dish) == pantry_dish_signature(new_dish):
                existing_ledger = await mongo_db.pantry_deductions.find_one(
                    {"userId": user_id, "date": meal_date, "dishId": dish_id},
                    session=session,
                )
                if existing_ledger:
                    continue
            shortages.extend(
                await deduct_pantry_dish(user_id, meal_date, new_dish, session, now)
            )

        await mongo_db.meal_logs.update_one(
            {"userId": user_id, "date": meal_date},
            {
                "$set": {
                    "dishes": dishes,
                    "waterMl": body.waterMl,
                    "calorieGoalKcal": daily_calorie_goal["targetKcal"] if daily_calorie_goal else None,
                    "nutritionTargets": daily_calorie_goal["nutritionTargets"] if daily_calorie_goal else None,
                    "updatedAt": now,
                },
                "$setOnInsert": {"userId": user_id, "date": meal_date, "createdAt": now},
            },
            upsert=True,
            session=session,
        )
        return shortages

    try:
        async with mongo_client.start_session() as session:
            pantry_shortages = await session.with_transaction(reconcile_meal_and_pantry)
    except OperationFailure as error:
        if error.code in {20, 303}:
            raise HTTPException(
                status_code=503,
                detail="Pantry-aware meal tracking requires MongoDB transactions. Use MongoDB Atlas or a replica set.",
            ) from error
        raise
    return {
        "date": meal_date,
        "dishes": dishes,
        "waterMl": body.waterMl,
        "pantryShortages": pantry_shortages,
        "calorieGoalKcal": daily_calorie_goal["targetKcal"] if daily_calorie_goal else None,
    }


def fetch_reel(url: str, folder: str) -> tuple[dict, str]:
    output = str(Path(folder) / "reel.%(ext)s")
    options = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "format": "best[ext=mp4]/best",
        "max_filesize": MAX_VIDEO_BYTES,
        "outtmpl": output,
        "restrictfilenames": True,
        "socket_timeout": 20,
    }
    with YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=True)
        path = downloader.prepare_filename(info)
    if not Path(path).exists():
        candidates = list(Path(folder).glob("reel.*"))
        if not candidates:
            raise RuntimeError("Instagram did not provide a downloadable video.")
        path = str(candidates[0])
    if Path(path).stat().st_size > MAX_VIDEO_BYTES:
        raise RuntimeError("The Reel video is too large to process (100 MB maximum).")
    return info, path


async def extract_recipe(url: str) -> dict:
    url = validate_reel_url(url)
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Recipe extraction is not configured. Set GEMINI_API_KEY on the server.")
    try:
        with tempfile.TemporaryDirectory(prefix="reeltotable-") as temp_dir:
            metadata, video_path = await asyncio.to_thread(fetch_reel, url, temp_dir)
            caption = (metadata.get("description") or "").strip()
            creator = metadata.get("uploader") or metadata.get("channel") or "Instagram creator"
            schema = {
                "title": "Extract a concise recipe title.",
                "creator": creator[:120],
                "reelUrl": url,
            }
            prompt = (
                "Extract a complete recipe from this Instagram Reel. Use the caption text and the attached video: "
                "listen for spoken ingredients and instructions, and read brief on-screen text. Combine all evidence, "
                "deduplicate ingredients and preserve quantities/units. For every ingredient, estimate the nutrients "
                "for amount and unitImp as the full quantity (not per 100 g); unitMet is an equivalent conversion, "
                "not an additional amount. Include energyKcal, proteinG, carbohydratesG, "
                "totalFatG, saturatedFatG, fiberG, sugarsG, sodiumMg, cholesterolMg, calciumMg, ironMg, magnesiumMg, "
                "potassiumMg, vitaminCMg, and vitaminDMcg. These values are approximate estimates, not laboratory "
                "measurements. If an ingredient quantity is unknown, use amount 0 and zero for its nutrient values; "
                "do not invent an amount. "
                "Set mealType to exactly one of Breakfast, Lunch, Dinner, Snack, Dessert, or Other. "
                "Set dietType to Vegetarian or Non-vegetarian; recipes containing meat, fish, poultry, or eggs "
                "must be Non-vegetarian. "
                "Use sourceBadges from Caption, Audio Voiceover, and On-Screen Text only when that source is present. "
                "Use brief actionable steps and useful tips. Provide reasonable metric factors for unit conversions.\n\n"
                f"Instagram metadata: {json.dumps(schema, ensure_ascii=False)}\n"
                f"Caption:\n{caption[:20000] or '(No caption provided)'}"
            )
            client = genai.Client(api_key=api_key)
            uploaded = await asyncio.to_thread(
                client.files.upload, file=video_path, config={"display_name": "reeltotable-reel"}
            )
            try:
                status = str(getattr(uploaded, "state", "")).upper()
                for _ in range(60):
                    if "PROCESSING" not in status:
                        break
                    await asyncio.sleep(2)
                    uploaded = await asyncio.to_thread(client.files.get, name=uploaded.name)
                    status = str(getattr(uploaded, "state", "")).upper()
                if "FAILED" in status:
                    raise RuntimeError("Google Gemini could not process the uploaded Reel video.")
                result = await asyncio.to_thread(
                    client.models.generate_content,
                    model="gemini-2.5-flash",
                    contents=[prompt, uploaded],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=RECIPE_OUTPUT_SCHEMA,
                    ),
                )
                parsed = result.parsed
                recipe = parsed.model_dump() if isinstance(parsed, ExtractedRecipe) else ExtractedRecipe.model_validate_json(result.text).model_dump()
                recipe["reelUrl"] = url
                recipe["creator"] = recipe.get("creator") or creator
                if caption and "Caption" not in recipe["sourceBadges"]:
                    recipe["sourceBadges"].append("Caption")
                recipe["nutrition"] = total_nutrients(recipe["ingredients"])
                recipe["calories"] = f"{recipe['nutrition']['energyKcal']:.0f} kcal"
                return recipe
            finally:
                if getattr(uploaded, "name", None):
                    try:
                        await asyncio.to_thread(client.files.delete, name=uploaded.name)
                    except Exception:
                        logger.warning("Unable to remove temporary Gemini upload %s", uploaded.name)
    except HTTPException:
        raise
    except Exception as exc:
        message = str(exc).lower()
        if any(term in message for term in ("private", "login required", "sign in", "not available")):
            raise HTTPException(
                status_code=422,
                detail="This Reel is private or unavailable. Use a public Reel that Instagram allows yt-dlp to access.",
            )
        logger.exception("Reel extraction failed")
        raise HTTPException(
            status_code=502,
            detail="Could not extract this Reel. Check that it is public and try again.",
        )


@app.post("/api/extract-reel")
async def extract_endpoint(
    body: ExtractionRequest, user: dict = Depends(authenticated_user)
) -> dict:
    del user
    return await extract_recipe(body.url)


def urls_in_export(value) -> list[str]:
    found = set()
    if isinstance(value, dict):
        for item in value.values():
            found.update(urls_in_export(item))
    elif isinstance(value, list):
        for item in value:
            found.update(urls_in_export(item))
    elif isinstance(value, str):
        for candidate in re.findall(
            r"https?://(?:www\.)?instagram\.com/reel/[A-Za-z0-9_-]+/?(?:\?[^\s\"'<>]*)?",
            value,
            flags=re.IGNORECASE,
        ):
            try:
                found.add(validate_reel_url(candidate))
            except HTTPException:
                continue
    return sorted(found)


async def run_import_job(job_id: str, urls: list[str], user_id: str) -> None:
    job = import_jobs[job_id]
    job["status"] = "processing"
    for url in urls:
        try:
            data = await extract_recipe(url)
            await save_recipe(user_id, data)
            job["completed"] += 1
        except Exception as exc:
            job["errors"].append({"url": url, "message": str(exc.detail) if isinstance(exc, HTTPException) else "Extraction failed."})
        finally:
            job["processed"] += 1
    job["status"] = "completed"


@app.post("/api/import-json", status_code=202)
async def import_json(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    user: dict = Depends(authenticated_user),
) -> dict:
    content = await file.read(MAX_IMPORT_BYTES + 1)
    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="The saved_posts.json file exceeds the 10 MB limit.")
    try:
        export = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=400, detail="Upload a valid Instagram saved_posts.json export.")
    urls = urls_in_export(export)
    if not urls:
        raise HTTPException(status_code=400, detail="No Instagram Reel links were found in this export.")
    job_id = str(uuid.uuid4())
    import_jobs[job_id] = {
        "id": job_id,
        "userId": user["id"],
        "status": "queued",
        "total": len(urls),
        "processed": 0,
        "completed": 0,
        "errors": [],
    }
    background_tasks.add_task(run_import_job, job_id, urls, user["id"])
    return {"importId": job_id, **import_jobs[job_id]}


@app.get("/api/import-json/{job_id}")
async def import_status(job_id: str, user: dict = Depends(authenticated_user)) -> dict:
    job = import_jobs.get(job_id)
    if not job or job["userId"] != user["id"]:
        raise HTTPException(status_code=404, detail="Import job not found or expired.")
    return {key: value for key, value in job.items() if key != "userId"}
