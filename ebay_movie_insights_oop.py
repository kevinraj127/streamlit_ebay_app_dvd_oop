import streamlit as st
import requests
import pandas as pd
import math
import random
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

# =========================
# USER CONFIG (secrets)
# =========================
CLIENT_ID = st.secrets["ebay"]["CLIENT_ID"]
CLIENT_SECRET = st.secrets["ebay"]["CLIENT_SECRET"]

# =========================
# CONSTANTS (DVD ONLY)
# =========================
DVD_CATEGORY_ID = "617"
MAX_PER_CALL = 200

SORT_OPTIONS = {
    "Best Match": "best_match",
    "Price: High to Low": "-price",
    "Price: Low to High": "price",
    "Newly Listed": "-startTime",
    "Ending Soonest": "endTime",
}

# eBay condition IDs used in the Movies & TV / media categories.
# Filtering happens server-side via conditionIds so unwanted listings never
# count against the fetch limit.
CONDITION_OPTIONS = {
    "Brand New": "1000",
    "Like New": "2750",
    "Very Good": "4000",
    "Good": "5000",
    "Acceptable": "6000",
    "Used / Pre-Owned": "3000",
}

# Hidden Gem title signals: OOP / Out of Print / Rare
HIDDEN_GEM_PATTERN = re.compile(r"\b(oop|out\s+of\s+print|rare)\b", re.IGNORECASE)

# Strip common hype words from normalized titles for better grouping
REMOVE_WORDS_PATTERN = re.compile(
    r"\b(oop|out\s+of\s+print|rare|htf|vhtf|hard\s+to\s+find|sealed|new|brand\s+new)\b",
    re.IGNORECASE,
)

# =========================
# AUTH
# =========================
@st.cache_data(ttl=3500)
def get_access_token():
    url = "https://api.ebay.com/identity/v1/oauth2/token"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    data = {"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"}
    auth = (CLIENT_ID, CLIENT_SECRET)
    try:
        r = requests.post(url, headers=headers, data=data, auth=auth, timeout=30)
        if r.status_code == 200:
            return r.json().get("access_token")
        st.error(f"OAuth token request failed: {r.status_code} - {r.text}")
        return None
    except Exception as e:
        st.error(f"OAuth request error: {str(e)}")
        return None

# =========================
# TITLE NORMALIZATION (for grouping)
# =========================
def title_mentions_hidden_gem(title: str) -> bool:
    return bool(HIDDEN_GEM_PATTERN.search(title)) if isinstance(title, str) else False

def normalize_title(title: str) -> str:
    """
    Normalize listing titles so variants group together:
    - lowercase
    - remove bracketed junk
    - remove OOP/rare/HTF/etc keywords (we keep them as a separate boolean flag)
    - remove common format tokens
    - remove punctuation
    """
    if not isinstance(title, str) or not title.strip():
        return ""

    t = title.lower()

    # remove bracketed parts like [DISC ONLY], (W/ Slipcover)
    t = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", t)

    # remove hype words including OOP/rare
    t = REMOVE_WORDS_PATTERN.sub(" ", t)

    # remove format tokens to reduce fragmentation
    t = re.sub(
        r"\b(dvd|blu\s*ray|bluray|4k|uhd|ws|widescreen|fullscreen|box\s*set|collector(s)?\s*edition)\b",
        " ",
        t,
    )

    # remove punctuation -> spaces
    t = re.sub(r"[^a-z0-9\s]", " ", t)

    # collapse whitespace
    t = re.sub(r"\s+", " ", t).strip()
    return t

# =========================
# OOP PRICE TIERS (FILTER)
# =========================
OOP_TIER_COMMON = "Common OOP ($15–30)"
OOP_TIER_UNCOMMON = "Uncommon OOP ($30–45)"
OOP_TIER_RARE = "Rare OOP ($45+)"
OOP_TIER_BELOW = "Below Threshold"

def oop_price_tier(median_price: float) -> str:
    try:
        p = float(median_price)
    except (TypeError, ValueError):
        return OOP_TIER_BELOW

    if p >= 45:
        return OOP_TIER_RARE
    if p >= 30:
        return OOP_TIER_UNCOMMON
    if p >= 15:
        return OOP_TIER_COMMON
    return OOP_TIER_BELOW

# =========================
# API CALLS
# =========================
def browse_search(token: str, min_price: float, max_price: float, limit: int, offset: int, sort_order: str, keyword: str = "", condition_ids=None):
    filter_parts = [
        f"price:[{min_price:.2f}..{max_price:.2f}]",
        "priceCurrency:USD",
        "buyingOptions:{FIXED_PRICE}",
        "itemLocationCountry:US"
    ]

    # Only add the condition filter when it would actually narrow anything —
    # an empty or full selection means "no restriction".
    if condition_ids:
        filter_parts.append("conditionIds:{" + "|".join(condition_ids) + "}")

    params = {
        "category_ids": DVD_CATEGORY_ID,
        "filter": ",".join(filter_parts),
        "delivery_country": "US",
        "limit": min(MAX_PER_CALL, limit),
        "offset": offset,
        "sort": sort_order,
        # PRODUCT is not a valid fieldgroup for item_summary/search — EXTENDED only
        "fieldgroups": "EXTENDED",
    }

    # Add keyword search if provided
    if keyword:
        params["q"] = keyword

    url = "https://api.ebay.com/buy/browse/v1/item_summary/search?" + urlencode(params)
    headers = {"Authorization": f"Bearer {token}"}
    return requests.get(url, headers=headers, timeout=45)

def fetch_item_details(token: str, item_id: str) -> dict:
    url = f"https://api.ebay.com/buy/browse/v1/item/{item_id}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        r = requests.get(url, headers=headers, timeout=30)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        st.warning(f"Failed to fetch details for item {item_id}: {str(e)}")
    return {}

# =========================
# DATA FETCH (DVD ONLY)
# =========================
@st.cache_data(ttl=1800)
def fetch_dvd_listings(
    min_price: float,
    max_price: float,
    sort_order_key: str,
    listings_to_fetch: int = 400,
    enrich: bool = False,
    enrich_target: int = 100,
    oop_only: bool = True,
    condition_ids: tuple = (),
):
    """
    Fetch DVD/Blu-ray fixed-price listings and optionally enrich a sample with detail calls.
    Core outputs:
      - Title_Mentions_Hidden_Gem
      - Norm_Title (for grouping)
      - Listing_Date (raw ISO string from itemCreationDate)

    If oop_only=True, only fetches listings with OOP/rare keywords in the eBay search.
    If oop_only=False, fetches all DVDs and flags OOP mentions client-side.
    """
    token = get_access_token()
    if not token:
        return pd.DataFrame()

    sort_order = SORT_OPTIONS[sort_order_key]

    # Determine search keyword
    keyword = "(OOP,rare,\"out of print\")" if oop_only else ""

    pages = max(1, math.ceil(listings_to_fetch / MAX_PER_CALL))
    all_rows = []
    prog = st.progress(0.0, text="Fetching DVD/Blu-ray summaries…")

    for p in range(pages):
        remaining = listings_to_fetch - len(all_rows)
        if remaining <= 0:
            break

        try:
            r = browse_search(
                token,
                min_price,
                max_price,
                remaining,
                p * MAX_PER_CALL,
                sort_order,
                keyword=keyword,
                condition_ids=list(condition_ids),
            )
            if r.status_code != 200:
                st.error(f"Browse API error on page {p+1}: {r.status_code} - {r.text}")
                break

            data = r.json()
            items = data.get("itemSummaries", [])

            for it in items:
                price_info = it.get("price", {})
                try:
                    price = float(price_info.get("value"))
                except (TypeError, ValueError):
                    continue

                title = it.get("title", "")
                all_rows.append(
                    {
                        "Title": title,
                        "Norm_Title": normalize_title(title),
                        "Title_Mentions_Hidden_Gem": title_mentions_hidden_gem(title),
                        "Price": price,
                        "Currency": price_info.get("currency", "USD"),
                        "Item_URL": it.get("itemWebUrl", ""),
                        "Item_ID": it.get("itemId", ""),
                        "Condition": it.get("condition", ""),
                        "Seller": it.get("seller", {}).get("username", ""),
                        "Listing_Date": it.get("itemCreationDate", ""),
                    }
                )

            prog.progress((p + 1) / pages, text=f"Fetched page {p+1}/{pages} — {len(all_rows)} items")

        except Exception as e:
            st.error(f"Error fetching page {p+1}: {str(e)}")
            break

    prog.empty()

    if not all_rows:
        return pd.DataFrame()

    df = pd.DataFrame(all_rows)

    # Optional enrichment (kept lightweight)
    if enrich and enrich_target > 0:
        ids = df["Item_ID"].dropna().unique().tolist()
        sample_n = min(int(enrich_target), len(ids))
        random.seed(42)
        sample_ids = random.sample(ids, sample_n)

        st.info(f"Optional enrichment: fetching detail for {sample_n} items…")
        eprog = st.progress(0.0, text="Fetching item details…")

        def extract_detail_fields(detail: dict):
            out = {"Studio": None, "Director": None, "Release Year": None, "Genre": None, "Format": None}
            raw = {}

            if "localizedAspects" in detail:
                for a in detail["localizedAspects"]:
                    name = (a.get("name") or "").strip()
                    val = a.get("value", "")
                    if name:
                        raw[name] = ", ".join(val) if isinstance(val, list) else str(val)

            if "itemSpecifics" in detail:
                for spec in detail["itemSpecifics"]:
                    name = (spec.get("name") or "").strip()
                    vals = spec.get("values", [])
                    if name and vals and name not in raw:
                        raw[name] = ", ".join(str(v) for v in vals if v)

            if "Genre" not in raw and "Style" in raw:
                raw["Genre"] = raw["Style"]

            def pick(target: str):
                t = target.lower()
                for k, v in raw.items():
                    lk = k.lower()
                    if t == "studio" and any(x in lk for x in ["studio", "publisher", "label"]):
                        return v.split(",")[0].strip()
                    if t == "director" and "director" in lk:
                        return v.split(",")[0].strip()
                    if t == "release year" and any(x in lk for x in ["release year", "year", "release date", "published"]):
                        return v.split(",")[0].strip()
                    if t == "genre" and any(x in lk for x in ["genre", "style"]):
                        return v.split(",")[0].strip()
                    if t == "format" and "format" in lk:
                        return v.split(",")[0].strip()
                return None

            out["Studio"] = pick("studio")
            out["Director"] = pick("director")
            out["Release Year"] = pick("release year")
            out["Genre"] = pick("genre")
            out["Format"] = pick("format")
            return out, raw

        enrich_map = {}
        detail_dates = {}
        for i, iid in enumerate(sample_ids, 1):
            detail = fetch_item_details(token, iid)
            if detail:
                mapped, raw = extract_detail_fields(detail)
                enrich_map[iid] = (mapped, raw)
                # itemCreationDate is reliably present on the detail endpoint,
                # unlike item_summary/search — backfill it when we have it.
                if detail.get("itemCreationDate"):
                    detail_dates[iid] = detail["itemCreationDate"]
            eprog.progress(i / sample_n, text=f"Fetched {i}/{sample_n} detail records")
        eprog.empty()

        # Safely add enrichment columns
        for col in ["Studio", "Director", "Release Year", "Genre", "Format", "Raw_Aspects_JSON"]:
            if col not in df.columns:
                df[col] = None

        for iid, (mapped, raw) in enrich_map.items():
            mask = df["Item_ID"] == iid
            for k, v in mapped.items():
                df.loc[mask, k] = v
            df.loc[mask, "Raw_Aspects_JSON"] = json.dumps(raw, ensure_ascii=False)

        # Backfill any blank Listing_Date values from the detail calls
        for iid, created in detail_dates.items():
            mask = (df["Item_ID"] == iid) & (df["Listing_Date"].astype(str).str.strip() == "")
            df.loc[mask, "Listing_Date"] = created

    return df

# =========================
# GROUPING / WATCHLIST
# =========================
def group_hidden_gem_titles(
    df: pd.DataFrame,
    min_median_price: float,
    min_listings: int,
    tier_filter=None,
):
    """
    Group by normalized title and summarize Hidden Gem signals (OOP / Out of Print / Rare).
    Adds OOP_Tier based on Median_Price and supports filtering by tier.
    """
    if df.empty:
        return pd.DataFrame()

    gem_df = df[df["Title_Mentions_Hidden_Gem"] & (df["Norm_Title"].str.len() > 0)].copy()
    if gem_df.empty:
        return pd.DataFrame()

    agg_kwargs = dict(
        Listings=("Price", "count"),
        Median_Price=("Price", "median"),
        Mean_Price=("Price", "mean"),
        Min_Price=("Price", "min"),
        Max_Price=("Price", "max"),
        Example_Title=("Title", "first"),
        Example_URL=("Item_URL", "first"),
    )

    # Carry recency into the watchlist too, when the dates parsed
    if "Days_Since_Listed" in gem_df.columns:
        agg_kwargs["Newest_Days_Listed"] = ("Days_Since_Listed", "min")

    grouped = (
        gem_df.groupby("Norm_Title")
        .agg(**agg_kwargs)
        .round(2)
        .reset_index()
    )

    grouped = grouped[
        (grouped["Listings"] >= int(min_listings)) &
        (grouped["Median_Price"] >= float(min_median_price))
    ].copy()

    if grouped.empty:
        return grouped

    grouped["OOP_Tier"] = grouped["Median_Price"].apply(oop_price_tier)

    # Apply tier filter if provided
    if tier_filter:
        grouped = grouped[grouped["OOP_Tier"].isin(tier_filter)].copy()

    # Sort helper score (kept neutral naming)
    grouped["Hidden_Gem_Score"] = (grouped["Median_Price"] * (1 + grouped["Listings"] / 10)).round(2)

    # Default sort: tier (common -> uncommon -> rare), then score/price/listings
    tier_order = {OOP_TIER_COMMON: 0, OOP_TIER_UNCOMMON: 1, OOP_TIER_RARE: 2, OOP_TIER_BELOW: 9}
    grouped["Tier_Order"] = grouped["OOP_Tier"].map(tier_order).fillna(9).astype(int)

    grouped = grouped.sort_values(
        ["Tier_Order", "Hidden_Gem_Score", "Median_Price", "Listings"],
        ascending=[True, False, False, False],
    ).drop(columns=["Tier_Order"])

    return grouped

# =========================
# DERIVED FIELDS
# =========================
def add_days_since_listed(df: pd.DataFrame) -> pd.DataFrame:
    """
    Parse Listing_Date (ISO string from itemCreationDate) into a real datetime
    and compute Days_Since_Listed relative to now. Computed outside the cached
    fetch function so the value stays accurate even when cached data is reused.

    Listing_Date is replaced with the parsed datetime so DatetimeColumn can
    format it; Days_Since_Listed uses nullable Int64 so missing dates don't
    promote the whole column to float.
    """
    if df.empty or "Listing_Date" not in df.columns:
        return df

    df = df.copy()
    parsed = pd.to_datetime(df["Listing_Date"], errors="coerce", utc=True)
    now = pd.Timestamp(datetime.now(timezone.utc))
    df["Listing_Date"] = parsed
    df["Days_Since_Listed"] = (now - parsed).dt.days.astype("Int64")
    return df

# =========================
# UI
# =========================
st.set_page_config(page_title="DVD Hidden Gem Watchlist", page_icon="💿", layout="wide")
st.title("💿 DVD/Blu-ray Hidden Gem Watchlist")
st.markdown(
    "Scans **DVD/Blu-ray fixed-price listings** and builds a grouped watchlist of titles that mention "
    "**OOP / Out of Print / Rare** in listing titles. Grouping is by **normalized title** to reveal repeat signals."
)

st.sidebar.header("⚙️ Parameters")
listings_count = st.sidebar.number_input("📊 Listings to Fetch", value=400, min_value=100, max_value=2000, step=50)

min_price = st.sidebar.number_input("💰 Min Listing Price ($)", value=25.0, min_value=0.0, step=1.0)
max_price = st.sidebar.number_input("💰 Max Listing Price ($)", value=75.0, min_value=1.0, step=1.0)

sort_order_key = st.sidebar.selectbox("🔄 Sort Order", list(SORT_OPTIONS.keys()), index=3)

st.sidebar.markdown("---")
st.sidebar.subheader("🔍 Search Mode")
search_mode = st.sidebar.radio(
    "Listing fetch strategy",
    ["All DVDs (broad scan)", "OOP keywords only (targeted)"],
    index=0,
    help="'All DVDs' fetches everything in price range, then flags OOP titles. 'OOP keywords only' pre-filters to listings mentioning OOP/rare/out of print."
)

st.sidebar.markdown("---")
st.sidebar.subheader("📀 Condition")
selected_conditions = st.sidebar.multiselect(
    "Include conditions",
    options=list(CONDITION_OPTIONS.keys()),
    default=list(CONDITION_OPTIONS.keys()),
    help="Filtered server-side by eBay, so excluded conditions don't eat into your fetch limit. Leave all selected for no filter.",
)

# Full selection == no restriction, so skip the filter entirely in that case
if selected_conditions and len(selected_conditions) < len(CONDITION_OPTIONS):
    condition_ids = tuple(CONDITION_OPTIONS[c] for c in selected_conditions)
else:
    condition_ids = ()

if not selected_conditions:
    st.sidebar.warning("No conditions selected — showing all.")

st.sidebar.markdown("---")
st.sidebar.subheader("💎 Hidden Gem Thresholds")
min_median_price = st.sidebar.number_input("Minimum Median Price", value=25.0, min_value=5.0, step=1.0)
min_listings = st.sidebar.slider("Min keyword listings per title (signal strength)", 1, 10, 2)

st.sidebar.markdown("---")
st.sidebar.subheader("🏷️ OOP Tier Filter")
tier_filter = st.sidebar.multiselect(
    "Show tiers",
    options=[OOP_TIER_COMMON, OOP_TIER_UNCOMMON, OOP_TIER_RARE],
    default=[OOP_TIER_COMMON, OOP_TIER_UNCOMMON, OOP_TIER_RARE],
)

st.sidebar.markdown("---")
enrich = st.sidebar.checkbox("Optional: Enrich some items with Studio/Director/Year", value=False)
detail_calls = 0
if enrich:
    detail_calls = st.sidebar.number_input("🔍 Detail Calls (optional)", value=100, min_value=25, max_value=1000, step=25)

st.sidebar.markdown("---")
show_debug = st.sidebar.checkbox("🛠️ Show data diagnostics", value=True)

browse_calls = math.ceil(int(listings_count) / MAX_PER_CALL)
st.sidebar.markdown(f"**API usage this run:** {browse_calls} browse + {int(detail_calls)} detail")

if st.sidebar.button("🚀 Find Hidden Gems", type="primary"):
    with st.spinner("📥 Fetching DVD/Blu-ray listings…"):
        df = fetch_dvd_listings(
            float(min_price),
            float(max_price),
            sort_order_key,
            listings_to_fetch=int(listings_count),
            enrich=bool(enrich),
            enrich_target=int(detail_calls) if enrich else 0,
            oop_only=(search_mode == "OOP keywords only (targeted)"),
            condition_ids=condition_ids,
        )

    if df.empty:
        st.error("No data returned. Try different parameters.")
        st.stop()

    df = add_days_since_listed(df)

    # ---- Diagnostics: tells you immediately whether eBay returned dates at all
    if show_debug:
        with st.expander("🛠️ Data diagnostics", expanded=True):
            dated = int(df["Listing_Date"].notna().sum()) if "Listing_Date" in df.columns else 0
            st.write(f"**Rows fetched:** {len(df)}")
            st.write(f"**Rows with a usable Listing_Date:** {dated} of {len(df)}")
            st.write("**Columns in DataFrame:**", list(df.columns))
            if "Condition" in df.columns:
                st.write("**Conditions returned:**")
                st.write(df["Condition"].value_counts().to_dict())
            if dated == 0:
                st.warning(
                    "eBay's item_summary/search did not return itemCreationDate for any row. "
                    "The date columns will render but stay empty. Enable enrichment to backfill "
                    "dates from the item detail endpoint, or use the 'Newly Listed' sort for recency."
                )

    tab1, tab2, tab3 = st.tabs(["💎 Hidden Gem Watchlist", "📋 Raw Listings", "📥 Downloads"])

    # Date columns first so they can't hide behind a horizontal scroll
    show_cols = [
        "Listing_Date",
        "Days_Since_Listed",
        "Title",
        "Price",
        "Condition",
        "Seller",
        "Item_URL",
    ]
    if enrich:
        for extra in ["Studio", "Director", "Release Year", "Genre", "Format"]:
            if extra in df.columns:
                show_cols.append(extra)

    # Guard against any column going missing so the tab renders instead of erroring
    show_cols = [c for c in show_cols if c in df.columns]

    shared_column_config = {
        "Item_URL": st.column_config.LinkColumn("Link", display_text="View Listing"),
        "Price": st.column_config.NumberColumn("Price", format="$%.2f"),
        "Listing_Date": st.column_config.DatetimeColumn("Listed On", format="YYYY-MM-DD"),
        "Days_Since_Listed": st.column_config.NumberColumn("Days Listed", format="%d days"),
    }

    with tab1:
        st.subheader("💎 Hidden Gem Watchlist (Grouped by normalized title)")
        watch = group_hidden_gem_titles(
            df,
            min_median_price=float(min_median_price),
            min_listings=int(min_listings),
            tier_filter=list(tier_filter) if tier_filter else None,
        )

        if watch.empty:
            st.info("No hidden gems found for these thresholds/tiers. Try widening the search or lowering min listings.")
        else:
            st.dataframe(
                watch,
                column_config={
                    "Example_URL": st.column_config.LinkColumn("Example Listing", display_text="View"),
                    "Median_Price": st.column_config.NumberColumn("Median Price", format="$%.2f"),
                    "Mean_Price": st.column_config.NumberColumn("Mean Price", format="$%.2f"),
                    "Min_Price": st.column_config.NumberColumn("Min", format="$%.2f"),
                    "Max_Price": st.column_config.NumberColumn("Max", format="$%.2f"),
                    "Hidden_Gem_Score": st.column_config.NumberColumn("Hidden Gem Score", format="%.2f"),
                    "Newest_Days_Listed": st.column_config.NumberColumn("Newest (days)", format="%d days"),
                },
                use_container_width=True,
                hide_index=True,
            )

            st.download_button(
                "📥 Download Hidden Gem Watchlist CSV",
                watch.to_csv(index=False),
                file_name="dvd_hidden_gems_watchlist.csv",
                mime="text/csv",
            )

    with tab2:
        st.subheader("📋 Raw Listings (newest first)")

        raw_display = df.sort_values("Days_Since_Listed", ascending=True, na_position="last")

        st.dataframe(
            raw_display[show_cols],
            column_config=shared_column_config,
            use_container_width=True,
            hide_index=True,
        )

    with tab3:
        st.subheader("📥 Downloads")

        download_df = df.sort_values("Days_Since_Listed", ascending=True, na_position="last")

        st.caption("Preview of the full dataset export (newest first):")
        st.dataframe(
            download_df[show_cols],
            column_config=shared_column_config,
            use_container_width=True,
            hide_index=True,
        )

        # Write clean YYYY-MM-DD dates to the CSV rather than full timestamps
        csv_df = download_df.copy()
        if "Listing_Date" in csv_df.columns:
            csv_df["Listing_Date"] = csv_df["Listing_Date"].dt.strftime("%Y-%m-%d")

        st.download_button(
            "Download full dataset CSV",
            csv_df.to_csv(index=False),
            file_name="dvd_listings_full.csv",
            mime="text/csv",
        )
