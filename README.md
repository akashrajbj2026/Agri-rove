# AgriRove Web (Flask + Postgres/SQLite + HTML frontend)

## Run locally
    pip install -r requirements.txt
    python train_model.py crop_data.csv     # creates crop_model.joblib (AI crop model)
    python app.py                           # http://localhost:5000   (uses local agrirove.db)

Flow (5 dots): 1 Sensor readings + NPK -> 2 Irrigation advisory (10-day forecast) -> 3 Area/Season/Water -> 4 Crops -> 5 Farming method.

## Deploy on Render
See render.yaml. Build: `pip install -r requirements.txt && python train_model.py crop_data.csv`.
Start: `gunicorn app:app --workers 1 --threads 4 --timeout 60 --bind 0.0.0.0:$PORT`.
Environment variables:
- DATABASE_URL  Postgres connection string (without it the app uses a local SQLite file, which Render's free tier wipes).
- ROVER_KEY     secret the rover sends as header `X-API-Key`. On Render the rover endpoint refuses all requests if this is unset.
- PYTHON_VERSION 3.12.3

## Rover (ESP32)
POST https://<your-app>.onrender.com/api/readings
Headers: Content-Type: application/json, X-API-Key: <ROVER_KEY>
Body: {"moisture": 34.5, "ph": 6.4}      (both fields required)
Use HTTPS (Render redirects plain HTTP). Free instances sleep after 15 min idle and need ~1 min to wake: use a 60 s timeout and retry.

## Security notes
- Inputs are range-checked in the browser AND on the server. Rate limit 60 req/min/IP (real client IP via ProxyFix).
- HTTPS + HSTS on Render. Keep ROVER_KEY secret (Render dashboard > Environment).
- Only load a .joblib file you trained yourself (it is a pickle); Render trains it during the build.

## Test-kit photo reader
Step 1 page -> "Read N, P, K or pH from a test-kit photo". Runs in the browser (photo never uploaded). Estimate by colour matching to YOUR kit's chart; moisture cannot be read reliably from a photo.
