"""Standalone vendor CRM extraction: a document in, a validated record out. Imports nothing from `agent`."""
from .extract import VendorExtractionError, extract_vendor, extract_vendor_traced

__all__ = ["VendorExtractionError", "extract_vendor", "extract_vendor_traced"]
