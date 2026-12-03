# ReelToTable

ReelToTable is a single-origin FastAPI web app: the API serves the existing frontend, PWA shell, and authenticated recipe API. Public Instagram Reels are downloaded temporarily with `yt-dlp` and analyzed by Google Gemini 2.5 Flash.

## Run locally

1. Use Python 3.12 or newer.
2. Create and activate a virtual environment, then install dependencies:

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
3. The compiled Tailwind stylesheet is included. To rebuild it after changing the frontend, install Node.js 22+ and run `npm ci` followed by `npm run build`.
4. Copy `.env.example` to `.env` and set `MONGODB_URI`, `JWT_SECRET`, and `GEMINI_API_KEY`. MongoDB is required; the app does not create or use a local database.
5. Start the server:

   ```powershell
   uvicorn backend.main:app --reload
   ```

Open `http://127.0.0.1:8000`. HTTPS is required for installable PWA and Web Share Target behavior outside localhost. Reel extraction requires a public Reel that Instagram permits `yt-dlp` to access; private posts cannot be fetched.

## Deploy on Render

Create a Render Blueprint from `render.yaml`, then set the secret `GEMINI_API_KEY` and `MONGODB_URI` in the service environment. The blueprint generates a JWT secret. The Docker image includes FFmpeg for `yt-dlp`; MongoDB is the only supported persistence backend.

## API overview

- `POST /api/auth/signup`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`
- `GET /api/recipes`, `POST /api/recipes`, `PATCH /api/recipes/{id}/notes`, `PATCH /api/recipes/{id}/favorite`, `POST /api/recipes/{id}/nutrition`, `DELETE /api/recipes/{id}`
- `GET /api/meal-tracker/profile`, `PUT /api/meal-tracker/profile`, `POST /api/meal-tracker/estimate`
- `GET /api/meal-tracker/daily/{YYYY-MM-DD}`, `PUT /api/meal-tracker/daily/{YYYY-MM-DD}`
- `GET /api/pantry?date=YYYY-MM-DD`, `POST /api/pantry`, `DELETE /api/pantry/{batchId}`
- `GET /api/medicines?date=YYYY-MM-DD`, `POST /api/medicines`, `PATCH /api/medicines/{medicineId}`, `DELETE /api/medicines/{medicineId}`, `POST /api/medicines/{medicineId}/doses`
- `GET /api/history/month?month=YYYY-MM`, `GET /api/history/day/{YYYY-MM-DD}`
- `POST /api/extract-reel` with `{"url":"https://www.instagram.com/reel/SHORTCODE/"}`
- `POST /api/import-json` as multipart form field `file`; poll `GET /api/import-json/{importId}` for status
- `GET /api/health`

Authentication uses an HttpOnly, SameSite=Lax JWT cookie. Extraction and JSON import require sign-in. Imported recipe data and notes are scoped to the owning account.

Recipes can also be added manually from the dashboard; manual entries may omit `reelUrl`, while any supplied Reel URL must be a valid Instagram Reel link.

Nutrition is estimated by Gemini per ingredient quantity, then totaled for the recipe and per serving. Estimates include energy, macronutrients, sodium, cholesterol, calcium, iron, magnesium, potassium, and vitamins C and D; they are approximate and not medical advice. Missing estimates are calculated automatically when a saved recipe is opened.

Extracted recipes are tagged with a meal type (breakfast, lunch, dinner, snack, or dessert) and diet type. Egg-containing recipes are classified as non-vegetarian. The cookbook filters combine meal type, diet, search, high-protein (>20 g per recipe), air-fryer method, and fridge ingredients. Fridge filters support custom ingredients, suggest ingredients from saved recipes, and match normalized ingredient names. Older recipes receive best-effort tags when loaded.

The Meal Tracker stores an adult user's profile and daily dish/ingredient/water logs in MongoDB, scoped to that user and local calendar date. Daily targets use Mifflin–St Jeor with an activity multiplier and a modest 300 kcal goal adjustment. Macro targets use body-weight-based protein (0.8 g/kg for sedentary maintenance, 1.8 g/kg for non-sedentary or gain goals, 2.0 g/kg for fat loss), 27.5% of calories for fat, remaining calories for carbohydrates, and 14 g fiber per 1,000 kcal. Water target is 32.5 ml/kg (the midpoint of 30–35 ml/kg), with 250 ml per tracked cup. Gemini estimates calories, protein, carbohydrates, fat, and fiber for each entered ingredient quantity. These general nutrition and hydration estimates are approximate and are not medical advice.

Pantry stock is stored as dated purchase batches, with optional category and shelf-life metadata. Mass and volume units are normalized (for example, kg to g and L to ml). The Pantry page shows purchases for the selected date and current remaining stock. Saving a meal deducts matching ingredient quantities from the oldest eligible batches; changing or removing a logged dish restores its prior batch allocations before recalculating. Ingredient matching requires a normalized name and compatible normalized unit, and insufficient stock is reported without blocking the meal log. Meal/pantry reconciliation uses MongoDB transactions, so use MongoDB Atlas or another replica-set deployment.

Medicine schedules are scoped to the signed-in user and saved in MongoDB. Each medicine can repeat every N gap days, specify a daily dose count and food timing, and include a start date and dosage note. The daily checklist advances one dose per tap, stores progress by medicine and date, and marks a medicine complete only after all of that day's doses are recorded.

History displays a month calendar with daily badges for calorie-goal status, grocery purchases, and medicine completion, plus a selected-day summary of nutrition, meals, medicine doses, and groceries. Daily meal entries store the calorie and macro targets in effect when saved so later profile changes do not rewrite recorded targets; older entries without a target snapshot use the current profile target where available.

The JSON import queue and its progress are held in application memory and run as FastAPI background tasks. Run one app process/instance when using this queue; use a durable external task queue before scaling horizontally or requiring recovery across restarts.
