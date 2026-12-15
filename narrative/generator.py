from datetime import datetime
from dotenv import load_dotenv

from pipeline.news import NewsAPIError, get_news_headlines
from narrative.llm import LLMError, complete
from narrative.guard import check

load_dotenv()

SAFE_DAILY_LIMIT = 9.0  # EPA annual NAAQS (2024 revision) — matches legend "Good" threshold


def get_severity_label(pm25):
    # AQI breakpoints per 2024 EPA revision (effective May 6, 2024)
    # Source: https://www.epa.gov/system/files/documents/2024-02/pm-naaqs-air-quality-index-fact-sheet.pdf
    # Last verified: April 2026
    # If EPA announces a new PM NAAQS rulemaking, update breakpoints here AND in:
    #   frontend/index.html — pm25Color(), pm25BadgeClass(), pm25Label(), legend rows, info tooltip
    if pm25 is None:
        return None
    if pm25 <= 9.0:
        return "Good"
    elif pm25 <= 35.4:
        return "Moderate"
    elif pm25 <= 55.4:
        return "Unhealthy for Sensitive Groups"
    elif pm25 <= 125.4:
        return "Unhealthy"
    elif pm25 <= 225.4:
        return "Very Unhealthy"
    else:
        return "Hazardous"


def humanize_pm25(pm25):
    """Express PM2.5 as a multiple of the EPA annual NAAQS (9 µg/m³, 2024 revision).
    This matches the 'Good' threshold shown in the legend."""
    if pm25 is None or pm25 <= SAFE_DAILY_LIMIT:
        return None
    ratio = pm25 / SAFE_DAILY_LIMIT
    if ratio < 1.5:
        return "just above the EPA annual standard"
    elif ratio < 2.0:
        return f"about {ratio:.1f}x the EPA annual standard"
    elif ratio < 3.0:
        return f"nearly {round(ratio)}x the EPA annual standard"
    else:
        return f"more than {int(ratio)}x the EPA annual standard"


def generate_fallback_narrative(county_data, date=None):
    """Build a factual four-sentence summary without an LLM or news provider.

    This keeps the county panel useful when DeepSeek or Guardian is temporarily
    unavailable. It deliberately uses only fields already present in the county
    layer, so the fallback cannot invent places, events, or attributed claims.
    """
    county_name = county_data.get("county_name", "Unknown")
    pm25_mean = county_data.get("pm25_mean")
    smoke_density = county_data.get("smoke_density")
    has_smoke = county_data.get("has_smoke") or False

    if date:
        try:
            formatted_date = (
                datetime.strptime(date, "%Y%m%d")
                .strftime("%B %d, %Y")
                .replace(" 0", " ")
            )
        except ValueError:
            formatted_date = date
    else:
        formatted_date = "the selected date"

    if has_smoke:
        density = str(smoke_density).lower() if smoke_density else "visible"
        sentence_1 = (
            f"Satellite observations detected {density} smoke over "
            f"{county_name} County on {formatted_date}."
        )
    else:
        sentence_1 = (
            f"Satellite observations did not detect smoke over {county_name} County "
            f"on {formatted_date}."
        )

    if pm25_mean is None:
        sentence_2 = (
            "No ground-level PM2.5 monitor reading is available for this county "
            "on the selected date."
        )
        if has_smoke:
            sentence_3 = (
                "Because ground monitor data is unavailable while smoke is present, "
                "check AirNow.gov for current conditions before deciding how much time "
                "to spend outside."
            )
        else:
            sentence_3 = (
                "The missing monitor reading means the satellite result alone cannot "
                "describe ground-level air quality."
            )
    else:
        severity = get_severity_label(pm25_mean)
        sentence_2 = (
            f"County monitors recorded a daily mean PM2.5 concentration of "
            f"{pm25_mean:.1f} µg/m³, classified as {severity} under current EPA thresholds."
        )
        guidance = {
            "Good": (
                "The reading was in the Good range, so it did not indicate a need "
                "for special precautions."
            ),
            "Moderate": (
                "People who are unusually sensitive to particle pollution can reduce "
                "prolonged outdoor exertion if they experience symptoms."
            ),
            "Unhealthy for Sensitive Groups": (
                "Children, older adults, and people with heart or lung conditions can "
                "reduce prolonged outdoor exertion to lower exposure."
            ),
            "Unhealthy": (
                "Children, older adults, people with heart or lung conditions, and anyone "
                "active outdoors can reduce exposure by limiting prolonged exertion and "
                "moving activities indoors."
            ),
            "Very Unhealthy": (
                "Everyone can reduce exposure by avoiding prolonged outdoor exertion, "
                "with sensitive groups staying indoors when possible."
            ),
            "Hazardous": (
                "Everyone can reduce exposure by staying indoors with filtered air and "
                "avoiding outdoor exertion, especially children, older adults, and people "
                "with heart or lung conditions."
            ),
        }
        sentence_3 = guidance[severity]

    sentence_4 = (
        "Satellite smoke coverage and county-level monitor readings describe different "
        "parts of an event, so conditions can vary within the county."
    )
    return " ".join((sentence_1, sentence_2, sentence_3, sentence_4))


def generate_narrative_with_fallback(county_data, date=None):
    """Return the best available narrative and a machine-readable source label."""
    try:
        return generate_narrative(county_data, date=date), "deepseek"
    except LLMError as exc:
        print(f"[narrative] DeepSeek unavailable; using sensor fallback: {exc}")
        return generate_fallback_narrative(county_data, date=date), "sensor_fallback"


def generate_narrative(county_data, date=None):
    county_name = county_data.get("county_name", "Unknown County")
    pm25_mean = county_data.get("pm25_mean")
    smoke_density = county_data.get("smoke_density")
    has_smoke = county_data.get("has_smoke") or False

    severity = get_severity_label(pm25_mean)

    if has_smoke and smoke_density:
        smoke_info = f"Smoke is present with {str(smoke_density).lower()} density."
    else:
        smoke_info = "No smoke is currently detected in this area."

    human_scale = None
    if pm25_mean is not None:
        human_scale = humanize_pm25(pm25_mean)
        if human_scale:
            pm25_info = (
                f"{pm25_mean:.1f} µg/m³ ({human_scale}) — "
                f"classified as {severity} by EPA standards"
            )
        else:
            pm25_info = f"{pm25_mean:.1f} µg/m³ — classified as {severity} by EPA standards"
    else:
        pm25_info = "No ground-based PM2.5 monitor data available"

    if date:
        try:
            formatted_date = (
                datetime.strptime(date, "%Y%m%d")
                .strftime("%B %d, %Y")
                .replace(" 0", " ")
            )
        except ValueError:
            formatted_date = date
    else:
        formatted_date = "Unknown date"

    # ── News context ───────────────────────────────────────────
    news_section = ""
    if date:
        try:
            headlines = get_news_headlines(county_name, date)
        except NewsAPIError as exc:
            # News is optional context. A Guardian outage or expired key must not
            # take down the primary sensor-based story generator.
            print(f"[narrative] Guardian context unavailable: {exc}")
            headlines = []
        if headlines:
            lines = []
            for h in headlines:
                line = f"- Headline: \"{h['title']}\""
                if h.get("summary"):
                    line += f"\n  Summary: {h['summary']}"
                line += f" ({h['source']})"
                lines.append(line)
            news_section = (
                "Guardian news context for this date — California wildfire/smoke articles only. "
                "Use specific facts from these articles to ground the narrative. "
                "Do NOT use any article that describes events outside California "
                "(other US states, other countries). If an article's events are in another state "
                "or country, skip it entirely.\n"
                + "\n".join(lines)
            )

    # ── Sentence-level instructions ────────────────────────────
    # Good air quality: no health guidance warranted — keep tone calm and factual
    if severity == "Good":
        health_instruction = (
            "Sentence 3 — Conditions: Air quality is within the Good range. "
            "No special precautions are needed. State this plainly and positively — "
            "do not issue precautionary health guidance that isn't warranted by the data."
        )
    elif pm25_mean is None:
        health_instruction = (
            "Sentence 3 — Health guidance: No PM2.5 monitor data is available. "
            "If smoke is present, note that people should check AirNow.gov for current "
            "readings rather than stating specific health thresholds."
        )
    else:
        health_instruction = (
            f"Sentence 3 — Health guidance: Give concrete guidance matched to the "
            f"{severity} classification. Name who is most at risk. Recommend a specific action. "
            "Do not write this as a public health advisory."
        )

    opening_instruction = (
        f"Sentence 1 — Opening: Choose ONE mode and commit to it:\n"
        f"  (a) A specific place, neighborhood, or landmark within {county_name} County "
        f"drawn from the news context — ONLY if the Guardian article explicitly names a "
        f"location inside {county_name} County. If you are not certain the location is "
        f"within {county_name} County, do NOT use mode (a) — use (b), (c), or (d) instead.\n"
        f"  (b) A concrete environmental or human condition directly caused by this event. "
        f"Do NOT use '[smoke descriptor] [verb] [county]' forms such as "
        f"'Heavy smoke blankets {county_name}', 'Smoke chokes {county_name}', "
        f"'Smoke hangs over {county_name}', or any similar construction. These restate the input.\n"
        f"  (c) A human action or impact INSIDE {county_name} County drawn directly from "
        f"California news (e.g. evacuations, closures) — only events located in {county_name} "
        f"County itself.\n"
        f"  (d) A contrast — what is normal for this time of year in {county_name} County vs. "
        f"what is happening now. This must be a TEMPORAL contrast about {county_name} County "
        f"itself; do NOT contrast it against another county or region.\n"
        f"Do NOT open with a generalization. Do NOT open with 'On [date]' or '{county_name} County'. "
        f"Sentence 1 must NOT name — and must NOT lead with — any county, city, region, or "
        f"place other than one physically inside {county_name} County. This includes broad "
        f"anchors like 'across California', 'statewide', or a neighboring county/city. "
        f"WRONG openers: 'In the wine country north of San Francisco...' (names San Francisco), "
        f"'While wildfires burn across California, {county_name} County...' (statewide anchor). "
        f"RIGHT: lead with a place, condition, or scene physically inside {county_name} County."
    )

    sections = []

    # ── Persona and accuracy rules ─────────────────────────────
    sections.append(
        "You are a senior environmental reporter at the LA Times writing a dispatch on deadline. "
        "You write with precision — every specific claim (names, places, numbers, events) must be "
        "traceable to the data or Guardian context provided below. "
        "Do not invent specific details, locations within the county, or events not mentioned "
        "in the source material. If no news context is available, stay strictly with what "
        "the data tells you.\n\n"
        f"Location: {county_name} County, California\n"
        f"Date: {formatted_date}\n"
        f"PM2.5: {pm25_info}\n"
        f"Smoke: {smoke_info}"
    )

    if pm25_mean is not None:
        sections.append(
            f"IMPORTANT: The PM2.5 level is classified as {severity}. "
            "Use this exact classification — do not reclassify based on your own judgment."
        )

    if news_section:
        sections.append(news_section)

    warning = county_data.get("data_quality_warning")
    if warning:
        sections.append(
            f"DATA QUALITY NOTE: {warning}\n"
            "Because of this, do NOT state that air quality is safe or good based solely "
            "on the PM2.5 reading. Acknowledge that monitoring data may be incomplete and "
            "recommend users verify with official sources."
        )

    sections.append(
        "If the news context contradicts the air quality data, prioritize the data. "
        "Do not imply conditions that contradict the PM2.5 classification. "
        "If news describes events more severe than the classification suggests, "
        "acknowledge the event but anchor all health guidance strictly to the "
        "PM2.5 classification provided."
    )

    # Build the data sentence instruction, pinning the pre-computed ratio string
    if human_scale:
        data_instruction = (
            f"Sentence 2 — Data: Connect the event to the PM2.5 reading. "
            f"For the ratio, use this exact phrase verbatim: \"{human_scale}\" — "
            f"do not calculate your own ratio or substitute different wording."
        )
    elif pm25_mean is not None:
        data_instruction = (
            f"Sentence 2 — Data: State that PM2.5 is {pm25_mean:.1f} µg/m³, "
            f"classified as {severity}, and note it is at or below the EPA 'Good' "
            f"threshold of 9 µg/m³ (the annual standard). Do NOT invent or cite any "
            f"other threshold number."
        )
    else:
        data_instruction = (
            "Sentence 2 — Data: Note that no ground-level PM2.5 monitor data is available "
            "for this county on this date."
        )

    sections.append(
        "Write a 4-sentence narrative structured as follows:\n\n"
        f"{opening_instruction}\n\n"
        f"{data_instruction}\n\n"
        f"{health_instruction}\n\n"
        "Sentence 4 — Context: One sentence of broader context about wildfire, smoke, "
        "air quality, or climate as it relates to this county or California. "
        "Do NOT reference unrelated news events (crime, politics, sports, etc.) "
        "and do NOT reference events in other states or countries. "
        "State this context directly as a plain factual statement. Do NOT attribute it "
        "to any person, official, title, agency, or group — no 'officials warn', "
        "'experts say', 'the fire chief said', 'meteorologists note', 'a study found', "
        "'authorities caution'. If you cannot state the context as a plain fact without "
        "inventing a source, choose simpler context you can state directly.\n\n"
        f"Geographic rule (STRICT): {county_name} County is the subject of this narrative. "
        f"You may ONLY name a specific city, landmark, or neighborhood in sentence 1 if "
        f"that place is physically inside {county_name} County, California. "
        f"If you are not certain, do not use it in sentence 1. "
        f"Out-of-county or out-of-state locations may only appear in sentences 2 or 4 "
        f"as broader context — never as the opening anchor.\n\n"
        "Writing rules (apply to ALL sentences, not just sentence 1):\n"
        "  - In no sentence use '[smoke/density descriptor] [verb] [county]' constructions "
        "(blankets, chokes, hangs over, settles over, covers, etc.) — these restate input data.\n"
        "  - Health guidance must name a specific population at risk and a specific action. "
        "Do not write advisory-voice ('residents are urged', 'officials warn', "
        "'health authorities recommend', 'it is important to', 'people should be aware').\n"
        "  - Do NOT attribute any quote, statement, or opinion to a person, official, agency, "
        "title, or group — whether named (e.g. 'Chief Jones') or generic (e.g. 'the fire chief', "
        "'officials', 'authorities', 'experts', 'scientists', 'meteorologists'). Inventing or "
        "implying a source is a serious error. State everything as plain fact without attribution. "
        "(The ONLY exception: you may write 'according to the Guardian' if and only if the claim "
        "comes directly from the Guardian context provided above.)\n"
        "  - Do NOT invent specific numbers (acreage, homes lost, evacuee counts, casualties, "
        "records) that are not present in the data or Guardian context above.\n\n"
        "Output all four sentences as a single unbroken paragraph. "
        "No line breaks between sentences. Flowing prose only."
    )

    prompt = "\n\n".join(sections)

    # Low temperature: this is a grounded, accuracy-critical task — every specific
    # claim must trace to the data or Guardian context. Higher temperatures made
    # DeepSeek fabricate named sources and numbers. (2026-06-22)
    #
    # DeepSeek still intermittently breaks two hard rules (attribution/advisory
    # voice, and naming another county in sentence 1) that the prompt alone can't
    # stop. So we run a deterministic guard and regenerate up to twice with a
    # pointed correction, keeping the cleanest draft if it never fully passes.
    text = complete(prompt, max_tokens=450, temperature=0.2)
    violations = check(text, county_name)
    if not violations:
        return text

    best_text, best_violations = text, violations
    for _ in range(2):
        correction = (
            "\n\nYour previous draft violated these strict rules:\n- "
            + "\n- ".join(violations)
            + "\nRewrite the four-sentence narrative fixing these specific problems. "
            "Keep everything else. Output only the narrative paragraph."
        )
        text = complete(prompt + correction, max_tokens=450, temperature=0.2)
        violations = check(text, county_name)
        if not violations:
            return text
        if len(violations) < len(best_violations):
            best_text, best_violations = text, violations

    return best_text


if __name__ == "__main__":
    result = generate_narrative({
        "county_name": "Los Angeles",
        "state": "06",
        "pm25_mean": 44.85,
        "smoke_density": "Light",
        "has_smoke": True,
    }, date="20250109")
    print(result)
