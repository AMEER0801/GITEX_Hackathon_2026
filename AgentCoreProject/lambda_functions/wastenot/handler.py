import math
from datetime import datetime, timedelta, timezone
import boto3
REGION = "us-west-2"
# Demo flag: the first available driver declines the first dispatch offer, once.
DEMO_DECLINE_FIRST = True
ddb = boto3.resource("dynamodb", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)
geo = boto3.client("geo-places", region_name=REGION)
routes = boto3.client("geo-routes", region_name=REGION)
sns = boto3.client("sns", region_name=REGION)
def _p(n): return ssm.get_parameter(Name=n)["Parameter"]["Value"]
DONORS = _p("/app/workshop/wastenot/donors-table")
RECIPIENTS = _p("/app/workshop/wastenot/recipients-table")
DRIVERS = _p("/app/workshop/wastenot/drivers-table")
ALERTS = _p("/app/workshop/wastenot/alerts-topic-arn")
def handler(event, context):
    # The Gateway passes "<target>___<tool>" in the client context; strip the target prefix.
    raw = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = raw.split("___")[-1] if "___" in raw else raw.split("__")[-1]
    return TOOLS[tool](**event)
def _km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
# Seed data is in Riyadh, so bias geocoding there.
RIYADH = [46.6753, 24.7136]
def _geocode(location):
    # "Cedar Avenue Hotel, Cedar Avenue, Riyadh" may not resolve; retry with the leading parts dropped.
    parts = [p.strip() for p in str(location).split(",") if p.strip()]
    for i in range(len(parts)):
        items = geo.geocode(QueryText=", ".join(parts[i:]), BiasPosition=RIYADH, MaxResults=1).get("ResultItems", [])
        if items:
            lon, lat = items[0]["Position"]
            return lat, lon
    return None
def register_surplus(donor_id, food_type, quantity, expiry_time, dietary_info):
    return {"listing_id": f"L-{donor_id}-{food_type}", "status": "listed", "quantity": quantity,
            "expiry_time": expiry_time, "dietary_info": dietary_info}
def _tags(value):
    """Normalise dietary info into lowercase tags: list of tags, or comma-separated string."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = [str(x) for x in value]
    else:
        parts = [str(value)]
    return [p.strip().lower() for p in parts if p.strip()]
def _num(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
def find_matches(food_type, quantity, location, radius_km, dietary_info=None):
    """Rank recipients and split the quantity across them by need and capacity.

    dietary_info: tags the food satisfies (list, or comma-separated string),
    for example ["halal", "low-salt"]. Hard rule: a recipient is excluded when
    any of their dietary_needs tags is not satisfied by the food.
    """
    tags = _tags(dietary_info)
    point = _geocode(location)
    rows = ddb.Table(RECIPIENTS).scan().get("Items", [])
    eligible, excluded = [], []
    for r in rows:
        needs = [t for t in _tags(r.get("dietary_needs")) if t not in ("none", "any")]
        # Hard rule: every dietary_needs tag must be in the food's tags.
        unmet = [t for t in needs if t not in tags]
        if unmet:
            excluded.append({"recipient_id": r["recipient_id"], "name": r.get("name"),
                             "reason": "dietary conflict: " + ", ".join(unmet)})
            continue
        d = _km(point[0], point[1], float(r["latitude"]), float(r["longitude"])) if point else None
        if d is not None and d > float(radius_km):
            continue
        eligible.append({"recipient_id": r["recipient_id"], "name": r.get("name"),
                         "need": _num(r.get("need")), "capacity": _num(r.get("capacity")),
                         "dietary_needs": r.get("dietary_needs"), "allocation": 0,
                         "distance_km": round(d, 2) if d is not None else None})
    # Nearest first; ties broken by larger need.
    eligible.sort(key=lambda x: (x["distance_km"] is None, x["distance_km"] or 0, -x["need"]))
    remaining = _num(quantity)
    allocation = []
    for c in eligible:
        portions = max(min(c["need"], c["capacity"], remaining), 0)
        c["allocation"] = portions
        if portions:
            allocation.append({"recipient_id": c["recipient_id"], "portions": portions})
        remaining -= portions
        if remaining <= 0:
            break
    return {"food_type": food_type, "quantity": _num(quantity), "tags": tags,
            "candidates": eligible[:3], "allocation": allocation, "leftover": remaining,
            "excluded": excluded}
def _as_id_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = [str(x) for x in value]
    else:
        parts = [str(value)]
    return [p.strip() for p in parts if p.strip()]
def _route_minutes(a, b):
    """Driving minutes between (lat, lon) points via Amazon Location geo-routes (TravelMode Car)."""
    resp = routes.calculate_routes(Origin=[a[1], a[0]], Destination=[b[1], b[0]], TravelMode="Car")
    route = (resp.get("Routes") or [{}])[0]
    secs = route.get("Summary", {}).get("Duration")
    if not secs:
        secs = sum(float(s.get("Duration", 0)) for s in
                   (route.get("Legs") or [{}])[0].get("VehicleLegDetails", {}).get("TravelSteps", []))
    return float(secs) / 60.0
def dispatch_driver(pickup, drops, declined_driver_ids=None):
    """Assign an available driver for a pickup and ordered drops.

    Stops are looked up in the recipients table, ordered nearest-first from the
    geocoded pickup, and given a cumulative ETA in minutes (geo-routes when
    available, haversine at 30 km/h otherwise).
    """
    declined = set(_as_id_list(declined_driver_ids))
    rows = ddb.Table(DRIVERS).scan().get("Items", [])
    avail = sorted((x for x in rows
                    if str(x.get("available")).lower() == "true" and x["driver_id"] not in declined),
                   key=lambda x: x["driver_id"])
    if not avail:
        return {"status": "no_driver_available", "pickup": pickup, "stops": list(drops),
                "declined_driver_ids": sorted(declined)}
    # Demo: the first available driver declines the first offer (no assignment made).
    if DEMO_DECLINE_FIRST and not declined:
        return {"status": "declined", "driver_id": avail[0]["driver_id"], "pickup": pickup,
                "stops": list(drops),
                "note": "demo: driver declined; retry with declined_driver_ids"}
    driver = avail[0]
    # Drop coordinates from the recipients table, ordered nearest-first from the pickup.
    recips = {r["recipient_id"]: r for r in ddb.Table(RECIPIENTS).scan().get("Items", [])}
    point = _geocode(pickup)
    stops = []
    for rid in drops:
        r = recips.get(rid) or {}
        if "latitude" in r and "longitude" in r:
            lat, lon = float(r["latitude"]), float(r["longitude"])
        else:
            lat, lon = None, None
        d = _km(point[0], point[1], lat, lon) if (point and lat is not None) else None
        stops.append({"recipient_id": rid, "latitude": lat, "longitude": lon,
                      "distance_km": round(d, 2) if d is not None else None})
    stops.sort(key=lambda s: (s["distance_km"] is None, s["distance_km"] or 0))
    # ETA per stop, cumulative along the route.
    eta_source = "geo-routes"
    try:
        legs = []
        cur = point
        for s in stops:
            if cur is None or s["latitude"] is None:
                raise ValueError("missing coordinates")
            legs.append(_route_minutes((cur[0], cur[1]), (s["latitude"], s["longitude"])))
            cur = (s["latitude"], s["longitude"])
        etas = [round(sum(legs[:i + 1]), 1) for i in range(len(legs))]
    except Exception:
        eta_source = "haversine-30kmh"
        etas, cur = [], point
        for s in stops:
            if cur is None or s["latitude"] is None:
                etas.append(None)
                continue
            d = _km(cur[0], cur[1], s["latitude"], s["longitude"])
            etas.append(round(d / 30.0 * 60.0, 1))
            cur = (s["latitude"], s["longitude"])
    for s, e in zip(stops, etas):
        s["eta_minutes"] = e
    return {"status": "assigned", "driver_id": driver["driver_id"], "driver_name": driver.get("name"),
            "vehicle": driver.get("vehicle"), "pickup": pickup,
            "stops": [{"recipient_id": s["recipient_id"], "distance_km": s["distance_km"],
                       "eta_minutes": s["eta_minutes"]} for s in stops],
            "eta_source": eta_source, "declined_driver_ids": sorted(declined)}
# Notification templates per language. Recipient names only; never contact details.
NOTIFY_TEMPLATES = {
    "ar": "WasteNot: سيتم تسليم {portions} حصة من {food_type} إلى {name} خلال {eta} دقيقة تقريبًا.",
    "en": "WasteNot: {portions} portions of {food_type} will be delivered to {name} in about {eta} minutes.",
}
def notify_party(recipient_id, language, eta_minutes, portions, food_type):
    """Notify a recipient via SNS in their language ('ar' or 'en') and return the message text."""
    lang = "ar" if str(language).strip().lower().startswith("ar") else "en"
    rows = ddb.Table(RECIPIENTS).scan().get("Items", [])
    name = next((r.get("name") for r in rows if r["recipient_id"] == recipient_id), recipient_id)
    message = NOTIFY_TEMPLATES[lang].format(portions=portions, food_type=food_type,
                                             name=name, eta=eta_minutes)
    sns.publish(TopicArn=ALERTS, Message=message)
    return {"recipient_id": recipient_id, "language": lang, "message": message}
def confirm_delivery(delivery_id, recipient_id, quantity):
    return {"delivered": True, "delivery_id": delivery_id, "recipient_id": recipient_id, "quantity": quantity}
def get_impact(donor_id, period):
    return {"donor_id": donor_id, "period": period, "note": "compute meals rescued and cost avoided"}
# Safe holding windows in minutes, from the Knowledge Base food-safety table.
# Produce has no room-temperature figure, so it uses the refrigerated window (our assumption).
SAFE_MINUTES = {
    "cooked_rice": {"room": 240, "chilled": 1440},
    "cooked_meat": {"room": 120, "chilled": 1440},
    "seafood": {"room": 120, "chilled": 1440},
    "vegetarian": {"room": 240, "chilled": 2880},
    "dairy": {"room": 120, "chilled": 1440},
    "bakery": {"room": 1440, "chilled": 4320},
    "produce": {"room": 2880, "chilled": 2880},
}
# Knowledge Base "When to refuse a rescue": any of these means the food is not safe for people.
REFUSE_FLAGS = {"spoiled", "served_on_buffet", "damaged_packaging", "temperature_abused"}
SERVE_BUFFER_MIN = 15
RIYADH_TZ = timezone(timedelta(hours=3))
# Demo processors for food that is not safe for people. Not real facilities.
PROCESSORS = [
    {"processor_id": "COMP-01", "name": "Riyadh Green Compost (demo)", "kind": "compost",
     "latitude": 24.7010, "longitude": 46.7240, "capacity_kg": 2000},
    {"processor_id": "BIO-01", "name": "North Riyadh Biogas (demo)", "kind": "biogas",
     "latitude": 24.7750, "longitude": 46.6400, "capacity_kg": 5000},
]
KG_PER_MEAL = 0.54           # ReFED meal-equivalent
CO2E_PER_KG_RESCUED = 2.5    # conservative, WRAP range 2.65-4
FERTILIZER_YIELD = 0.15      # Ne'ma hotel programme: 50,366 kg fertiliser from 335,000 kg waste
CO2E_PER_KG_COMPOSTED = 0.55  # landfill methane avoided, lower bound (NSW EPA)
def _parse_time(value, now):
    """Accept ISO 8601 or HH:MM (today, Riyadh time)."""
    value = str(value).strip()
    if len(value) <= 5 and ":" in value:
        h, m = value.split(":")
        return now.replace(hour=int(h), minute=int(m), second=0, microsecond=0)
    t = datetime.fromisoformat(value)
    return t if t.tzinfo else t.replace(tzinfo=RIYADH_TZ)
def assess_food(food_type, prepared_at=None, storage="room", condition_flags=None, transit_minutes=0,
                minutes_since_prepared=None, now=None):
    """Deterministic safety triage: route the food to people or to compost."""
    now = _parse_time(now, datetime.now(RIYADH_TZ)) if now else datetime.now(RIYADH_TZ)
    windows = SAFE_MINUTES.get(food_type)
    if not windows:
        return {"error": f"unknown food_type {food_type}", "known_types": sorted(SAFE_MINUTES)}
    window = windows["chilled" if storage == "chilled" else "room"]
    if minutes_since_prepared is not None:
        elapsed = int(minutes_since_prepared)
    elif prepared_at:
        elapsed = int((now - _parse_time(prepared_at, now)).total_seconds() // 60)
    else:
        return {"error": "give prepared_at or minutes_since_prepared"}
    minutes_left = window - elapsed - int(transit_minutes)
    flags = sorted(REFUSE_FLAGS & {str(f).lower() for f in (condition_flags or [])})
    reasons = [f"refusal rule: {f}" for f in flags]
    if minutes_left - SERVE_BUFFER_MIN <= 0:
        reasons.append(f"safe window closed: {window} min window, {elapsed} min elapsed, {transit_minutes} min transit")
    if reasons:
        return {"route": "compost", "safe_for_people": False, "reasons": reasons,
                "minutes_left": max(minutes_left, 0)}
    urgency = "high" if minutes_left < 90 else "medium" if minutes_left < 240 else "low"
    return {"route": "people", "safe_for_people": True, "urgency": urgency,
            "minutes_left": minutes_left, "window_minutes": window, "elapsed_minutes": elapsed}
def find_processors(location, kg, radius_km=30):
    """Nearest compost or biogas processors with capacity for food that is not safe for people."""
    point = _geocode(location)
    out = []
    for p in PROCESSORS:
        if float(kg) > p["capacity_kg"]:
            continue
        d = _km(point[0], point[1], p["latitude"], p["longitude"]) if point else None
        if d is not None and d > float(radius_km):
            continue
        out.append({"processor_id": p["processor_id"], "name": p["name"], "kind": p["kind"],
                    "distance_km": round(d, 2) if d is not None else None})
    out.sort(key=lambda x: (x["distance_km"] is None, x["distance_km"] or 0))
    return {"kg": kg, "candidates": out}
def calculate_impact(meals_rescued=0, kg_composted=0):
    """Impact of one rescue: meals to people, and fertilizer from the rest. Nothing goes to landfill."""
    meals, kg_c = float(meals_rescued), float(kg_composted)
    kg_food = meals * KG_PER_MEAL
    return {"meals_rescued": int(meals), "kg_food_rescued": round(kg_food, 1),
            "co2e_avoided_kg": round(kg_food * CO2E_PER_KG_RESCUED + kg_c * CO2E_PER_KG_COMPOSTED, 1),
            "kg_composted": round(kg_c, 1), "fertilizer_kg": round(kg_c * FERTILIZER_YIELD, 1),
            "kg_to_landfill": 0}
TOOLS = {"register_surplus": register_surplus, "find_matches": find_matches,
         "dispatch_driver": dispatch_driver, "confirm_delivery": confirm_delivery,
         "get_impact": get_impact, "assess_food": assess_food,
         "find_processors": find_processors, "calculate_impact": calculate_impact,
         "notify_party": notify_party}
