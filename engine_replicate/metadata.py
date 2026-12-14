PROVIDER_NAME = "Replicate"
PROVIDER_HOMEPAGE = "https://replicate.com"
PLATFORM = "replicate"
API_KEY_ENV_VAR = "REPLICATE_API_TOKEN"
API_KEY_PATTERN = r"^r8_"
# Where the provider can be reached and paid for: distinct values from {"global", "china"}.
SERVICE_REGIONS = ("global",)
# Distinct two-letter upper-case ISO 3166-1 codes of countries the provider refuses.
REFUSED_COUNTRIES: tuple[str, ...] = ()
