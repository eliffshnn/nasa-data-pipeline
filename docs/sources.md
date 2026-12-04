# Data Sources

## 1. NASA Near Earth Object Web Service (NeoWs)

- **source_name:** NASA NeoWs (Asteroid Feed & Orbit)
- **provider:** NASA Open APIs / Center for Near Earth Object Studies (CNEOS)
- **url:** https://api.nasa.gov/#asteroids-neows
- **access_method:** REST API, API key required (`NASA_API_KEY`)
- **licence:** Public Domain / NASA API Terms of Use
- **terms_notes:** Free public access under standard NASA API rate limits. Data can be stored locally for analysis. The pipeline uses approximately 350 API requests per run, while NASA's standard API rate limit is 1,000 requests per hour. API usage should be monitored to avoid exceeding this limit.
- **update_cadence:** Feed ingestion runs according to the pipeline schedule. Missing date ranges are recovered during subsequent runs using overlap and catch-up logic. NASA Feed requests are split into chunks of up to 7 days.
- **coverage:** Historical and upcoming asteroid close approaches and orbital elements.
- **record_meaning:** One row/record represents an asteroid's close approach event or orbital parameters mapped by asteroid ID.
- **join_key:** `id` (Asteroid ID joins the feed/approach data to the orbit data table).
- **first_retrieved:** 2026-10-12
- **known_issues:** High volume of nested JSON structures, pagination required for large ranges, and limited hazardous asteroid counts compared to safe ones. Feed ingestion uses a 2-day overlap to account for potential data updates and a 30-day catch-up window per run. Larger Feed date ranges are split into chunks of up to 7 days.