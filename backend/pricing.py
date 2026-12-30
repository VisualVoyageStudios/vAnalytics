"""Prices and business details. Everything can be overridden with environment variables on Render."""
import os

LIFETIME_PRICE_ZAR = float(os.getenv("LIFETIME_PRICE_ZAR", "1799.99"))   # bank transfer
MONTHLY_PRICE_ZAR  = float(os.getenv("MONTHLY_PRICE_ZAR",  "359.99"))    # bank transfer, covers 30 days
LIFETIME_PRICE_USD = float(os.getenv("LIFETIME_PRICE_USD", "99.99"))     # cryptocurrency — lifetime only
MONTHLY_PERIOD_DAYS = 30

# 5 x R359.99 = R1,799.95 — four cents short of R1,799.99. Anything within this many cents counts as paid in full.
CONVERSION_TOLERANCE = 0.05

CRYPTO_COINS = ("BTC", "ETH", "XRP", "USDT")

# Shown on invoices. Set BUSINESS_ADDRESS / BUSINESS_REG / BUSINESS_VAT on Render to print them.
BUSINESS = {
    "name":    os.getenv("BUSINESS_NAME",    "Voyager Analytics"),
    "tagline": os.getenv("BUSINESS_TAGLINE", "Sole proprietorship, South Africa"),
    "email":   os.getenv("BUSINESS_EMAIL",   "visualvoyagerbsn@gmail.com"),
    "phone":   os.getenv("BUSINESS_PHONE",   "+27 81 475 8138"),
    "address": os.getenv("BUSINESS_ADDRESS", ""),
    "reg":     os.getenv("BUSINESS_REG",     ""),
    "vat":     os.getenv("BUSINESS_VAT",     ""),     # leave empty if you are not VAT registered
    "footer":  os.getenv("INVOICE_FOOTER",   "Thank you for your business."),
}