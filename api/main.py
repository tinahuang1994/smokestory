import os
import io
import json
import math
import requests
import pandas as pd
from datetime import datetime, date as date_type
import geopandas as gpd
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from pipeline.build_layer import build_county_layer, COUNTIES_PATH
from pipeline.epa_aqs import get_pm25_readings
from pipeline.goes_hms import get_smoke_polygons
from pipeline.viirs_fire import get_active_fires
from pipeline.news import NewsAPIError, get_news_headlines
from narrative.generator import generate_narrative_with_fallback
from narrative.llm import LLMError, complete

load_dotenv()

app = FastAPI(title="SmokeStory")

# Gzip-compress responses. The county GeoJSON layer is ~284 KB uncompressed but
# is highly repetitive coordinate text that compresses to roughly a fifth of
# that, cutting the dominant transfer cost of a page load.
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve frontend
frontend_path = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.exists(frontend_path):
    app.mount("/static", StaticFiles(directory=frontend_path), name="static")

@app.get("/")
async def serve_frontend():
    return FileResponse(os.path.join(frontend_path, "index.html"))

@app.get("/impact")
async def impact_page():
    return FileResponse(os.path.join(frontend_path, "impact.html"))

@app.get("/methodology")
async def methodology_page():
    return FileResponse(os.path.join(frontend_path, "methodology.html"))

def validate_date(date_str: str):
    try:
        d = datetime.strptime(date_str, "%Y%m%d").date()
    except ValueError:
        raise HTTPException(status_code=400,
            detail="Invalid date format. Use YYYYMMDD (e.g. 20250109).")
    if d < date_type(2005, 8, 1):
        raise HTTPException(status_code=400,
            detail="No data available before August 2005. HMS smoke data begins August 2005.")
    if d > date_type.today():
        raise HTTPException(status_code=400,
            detail="Cannot request future dates.")
    return d


def check_data_quality(county_data):
    pm25 = county_data.get("pm25_mean")
    has_smoke = county_data.get("has_smoke") or False

    if has_smoke and pm25 is not None and pm25 < 15:
        return "⚠️ Data quality notice: Smoke is detected over this county but PM2.5 readings are unusually low. EPA monitors sometimes go offline during major fire events due to evacuations or power outages, producing misleadingly low readings. This data may not reflect actual conditions. Cross-reference with AirNow.gov for this date."
    if has_smoke and pm25 is None:
        return "⚠️ No ground monitor data available for this county on this date. Smoke is present per satellite data. Check AirNow.gov for historical air quality information."
    return None


class ChatRequest(BaseModel):
    question: str
    county_data: dict


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/county/{state_code}/{county_name}/{date}")
async def get_county(state_code: str, county_name: str, date: str):
    validate_date(date)
    counties = build_county_layer(state_code, date)
    match = next(
        (c for c in counties if c["county_name"].lower() == county_name.lower()),
        None,
    )
    if match is None:
        raise HTTPException(status_code=404, detail=f"County '{county_name}' not found")
    warning = check_data_quality(match)
    match["data_quality_warning"] = warning
    narrative, narrative_source = generate_narrative_with_fallback(match, date)
    return {
        **match,
        "narrative": narrative,
        "narrative_source": narrative_source,
    }


@app.get("/top-stories/{date}")
async def top_stories(date: str):
    validate_date(date)
    counties = build_county_layer("06", date)
    filtered = [c for c in counties if c["has_smoke"] and c["pm25_mean"] is not None]
    filtered.sort(key=lambda c: c["pm25_mean"], reverse=True)
    results = []
    for county in filtered[:3]:
        narrative, narrative_source = generate_narrative_with_fallback(county, date)
        results.append({
            **county,
            "narrative": narrative,
            "narrative_source": narrative_source,
        })
    return results


@app.post("/chat")
async def chat(body: ChatRequest):
    county = body.county_data
    prompt = f"""You are a helpful air quality assistant for SmokeStory.

County context:
- County: {county.get("county_name")}, state FIPS {county.get("state")}
- Smoke present: {county.get("has_smoke")}
- Smoke density: {county.get("smoke_density")}
- PM2.5 mean: {county.get("pm25_mean")}

User question: {body.question}

Answer in plain English, keeping your response concise and accessible.

Always end your response with this line on its own:
For medical advice, consult your doctor or local health authority. For current air quality, visit AirNow.gov."""

    try:
        answer = complete(prompt, max_tokens=300)
        return {"answer": answer}
    except LLMError as exc:
        print(f"[chat] DeepSeek unavailable ({exc.reason}): {exc}")
        raise HTTPException(
            status_code=503,
            detail={
                "message": "The AI assistant is temporarily unavailable.",
                "provider": "deepseek",
                "reason": exc.reason,
            },
        ) from exc


@app.get("/news/{county_name}/{date}")
async def news(county_name: str, date: str):
    validate_date(date)
    try:
        headlines = get_news_headlines(county_name, date)
        return {"headlines": headlines}
    except NewsAPIError as exc:
        print(f"[news] Guardian integration unavailable ({exc.reason}): {exc}")
        raise HTTPException(
            status_code=502,
            detail={
                "message": "News context is temporarily unavailable.",
                "provider": "guardian",
                "reason": exc.reason,
            },
        ) from exc


EMPTY_FC = {"type": "FeatureCollection", "features": []}


# In-memory response cache for historical map layers. EPA PM2.5, NOAA smoke, and
# NASA fire data for a date older than ~2 weeks is finalized and never changes,
# so caching it avoids re-hitting those slow external APIs on every page load
# (the dominant warm-state cost). Recent dates (last 14 days) still update and
# are never cached. The cache clears naturally whenever the free-tier instance
# cold-starts, and on a soft size cap. Only successful results are cached —
# transient fetch failures are not, so a hiccup isn't frozen in.
_map_cache = {}


def _cacheable(date_str):
    try:
        d = datetime.strptime(date_str, "%Y%m%d").date()
    except ValueError:
        return False
    return (date_type.today() - d).days > 14


def _cache_get(kind, date_str):
    return _map_cache.get((kind, date_str)) if _cacheable(date_str) else None


def _cache_put(kind, date_str, value):
    if _cacheable(date_str):
        if len(_map_cache) > 300:
            _map_cache.clear()
        _map_cache[(kind, date_str)] = value
    return value


@app.get("/map/smoke/{date}")
async def map_smoke(date: str):
    cached = _cache_get("smoke", date)
    if cached is not None:
        return JSONResponse(content=cached)
    gdf = get_smoke_polygons(date)
    if gdf is None or gdf.empty:
        return JSONResponse(content=_cache_put("smoke", date, dict(EMPTY_FC)))
    fc = json.loads(gdf.to_json())
    return JSONResponse(content=_cache_put("smoke", date, fc))


FIRMS_KEY = os.getenv("FIRMS_MAP_KEY")
BBOX = "-124.4,32.5,-114.1,42.0"


@app.get("/map/fires/{date}")
async def map_fires(date: str):
    cached = _cache_get("fires", date)
    if cached is not None:
        return JSONResponse(content=cached)

    requested = datetime.strptime(date, "%Y%m%d").date()
    days_ago = (date_type.today() - requested).days

    if days_ago <= 10:
        day_range = max(1, days_ago + 1)
        df = get_active_fires(BBOX, day_range)
    else:
        # Archive endpoint for historical dates
        archive_date = requested.strftime("%Y-%m-%d")
        url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{FIRMS_KEY}/VIIRS_SNPP_SP/{BBOX}/1/{archive_date}"
        try:
            resp = requests.get(url)
            resp.raise_for_status()
            df = pd.read_csv(io.StringIO(resp.text))
        except Exception as e:
            # Transient fetch failure — do not cache, so a retry can succeed.
            print(f"Error fetching archive fire data: {e}")
            return JSONResponse(content=EMPTY_FC)

    if df is None or df.empty:
        return JSONResponse(content=_cache_put("fires", date, dict(EMPTY_FC)))

    features = []
    for _, row in df.iterrows():
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
        except (KeyError, ValueError):
            continue
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {
                "frp": row.get("frp"),
                "brightness": row.get("bright_ti4") or row.get("brightness"),
            },
        })
    fc = {"type": "FeatureCollection", "features": features}
    return JSONResponse(content=_cache_put("fires", date, fc))


CA_COUNTIES_URL = "https://raw.githubusercontent.com/codeforamerica/click_that_hood/master/public/data/california-counties.geojson"

# The CA county boundary GeoJSON (~400 KB) is static and never changes, but it
# was being re-downloaded from GitHub on EVERY /map/pm25 request — ~3s of pure
# overhead per page load. Fetch it once and cache the raw JSON text in memory;
# json.loads() per request returns a fresh mutable copy (callers mutate feature
# properties) in a few ms.
_ca_counties_text = None


def _load_ca_counties():
    global _ca_counties_text
    if _ca_counties_text is None:
        resp = requests.get(CA_COUNTIES_URL, verify=False, timeout=30)
        resp.raise_for_status()
        _ca_counties_text = resp.text
    return json.loads(_ca_counties_text)


@app.get("/map/pm25/06/{date}")
async def map_pm25(date: str):
    # 0. Serve a cached merged response for finalized historical dates (the EPA
    #    AQS fetch below is the dominant warm-state cost of a page load).
    cached = _cache_get("pm25", date)
    if cached is not None:
        return Response(content=cached, media_type="application/json")

    # 1. Load California county boundaries (cached in memory after first fetch)
    try:
        geojson = _load_ca_counties()
        features = geojson.get("features", [])
        print(f"[map_pm25] Loaded {len(features)} California county features")
    except Exception as e:
        print(f"[map_pm25] County GeoJSON fetch failed: {e}")
        return Response(content=json.dumps(EMPTY_FC), media_type="application/json")

    # 2. Fetch PM2.5 readings and build a lowercase name → pm25_mean lookup
    readings = get_pm25_readings("06", date, date)
    pm25_by_name = {}
    if readings:
        df = pd.DataFrame(readings)
        if "county" in df.columns and "arithmetic_mean" in df.columns:
            pm25_by_name = (
                df.groupby(df["county"].str.lower())["arithmetic_mean"]
                .mean()
                .to_dict()
            )
    print(f"[map_pm25] PM2.5 data for {len(pm25_by_name)} counties on {date}")

    # 3. Merge PM2.5 into each feature by case-insensitive name match
    matched = 0
    for feat in features:
        props = feat.setdefault("properties", {})
        name = props.get("name", "")
        props["county_name"] = name
        pm25 = pm25_by_name.get(name.lower())
        props["pm25_mean"] = pm25
        props["smoke_density"] = None
        props["has_smoke"] = False
        if pm25 is not None:
            matched += 1
    print(f"[map_pm25] Matched PM2.5 data for {matched}/{len(features)} counties")

    payload = json.dumps(geojson)
    return Response(content=_cache_put("pm25", date, payload), media_type="application/json")


# To run:
# uvicorn api.main:app --reload

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
