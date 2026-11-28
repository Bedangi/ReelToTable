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
- `GET /api/recipes`, `POST /api/recipes`, `PATCH /api/recipes/{id}/notes`, `POST /api/recipes/{id}/nutrition`, `DELETE /api/recipes/{id}`
- `POST /api/extract-reel` with `{"url":"https://www.instagram.com/reel/SHORTCODE/"}`
- `POST /api/import-json` as multipart form field `file`; poll `GET /api/import-json/{importId}` for status
- `GET /api/health`

Authentication uses an HttpOnly, SameSite=Lax JWT cookie. Extraction and JSON import require sign-in. Imported recipe data and notes are scoped to the owning account.

Nutrition is estimated by Gemini per ingredient quantity, then totaled for the recipe and per serving. Estimates include energy, macronutrients, sodium, cholesterol, calcium, iron, magnesium, potassium, and vitamins C and D; they are approximate and not medical advice. Missing estimates are calculated automatically when a saved recipe is opened.

Extracted recipes are tagged with a meal type (breakfast, lunch, dinner, snack, or dessert) and diet type. Egg-containing recipes are classified as non-vegetarian. The cookbook filters can combine these tags with the existing search, cuisine/category, and fridge filters; fridge filters support custom ingredients, suggest ingredients from saved recipes, and match normalized ingredient names. Older recipes receive best-effort tags when loaded.

The JSON import queue and its progress are held in application memory and run as FastAPI background tasks. Run one app process/instance when using this queue; use a durable external task queue before scaling horizontally or requiring recovery across restarts.
