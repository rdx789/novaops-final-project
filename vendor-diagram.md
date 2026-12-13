# Vendor workflow: CRM extraction

One model call proposes a vendor record. Code decides everything else.

**Kind:** standalone, synchronous feature. A document is handed to a function.

`extract_vendor(document, source_name)` in `vendor/extract.py` takes the document text and returns the record with its follow-up questions in the same call. It raises `VendorExtractionError` if the record is invalid. It does not use the agent, the graph or the MCP server. It needs no database or state, and nothing happens after it returns.

```mermaid
flowchart TD
    A["Source document<br/>email, form or transcript"]:::io
    B["Build tool schema<br/>from the shared JSON schema"]:::code
    C["Forced tool call<br/>Bedrock, temperature 0, 3 tries"]:::model
    D["Normalise<br/>blank to null, find missing fields"]:::code
    E["Follow-up questions<br/>one per missing field"]:::code
    F["Validate<br/>JSON Schema 2020-12 plus formats"]:::code
    G["Valid record<br/>returned with its questions"]:::ok
    H["VendorExtractionError<br/>nothing is returned"]:::bad

    A --> B --> C --> D --> E --> F
    F -->|valid| G
    F -->|invalid| H
    C -.->|"retries exhausted or non-transient error"| H

    classDef model fill:#EEEDFE,stroke:#534AB7,color:#3C3489
    classDef code fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef io fill:#F1EFE8,stroke:#5F5E5A,color:#444441
    classDef ok fill:#EAF3DE,stroke:#3B6D11,color:#27500A
    classDef bad fill:#FCEBEB,stroke:#A32D2D,color:#791F1F
```

Purple is the model. Teal is deterministic code.

## Steps

| Step | Where | What happens |
| ---- | ----- | ------------ |
| Build tool schema | `vendor/extract.py` | Loads `data/workflows/vendor/schemas/vendor_extraction_result.schema.json`, inlines `$ref`s and drops internal marks. The model is not asked for `source_id` or `missing_required_fields`. Required CRM fields come from the schema's `x-crm-required` marks. |
| Forced tool call | `forced_tool.py` | Raw boto3 `converse` with the tool forced and temperature 0. Up to 3 attempts with jittered backoff, on transient errors only (timeouts, connection resets, 429, 5xx). Auth and validation errors fail at once. |
| Normalise | `build_result` | Blank strings become null. The missing fields are computed from the nulls, not taken from the model. |
| Follow-up questions | `build_result` | Exactly one question per missing field. If the model forgot one, a fallback question is added. |
| Validate | `build_result` | `Draft202012Validator` with a `FormatChecker`. A failure raises `VendorExtractionError`. |

## Expected results on the three sources

| Source | Missing fields |
| ------ | -------------- |
| Vendor intake form | none |
| Procurement email chain | `payment_terms` |
| Discovery call transcript | `legal_name`, `security_review_required` |

`evals/run_vendor.py` checks these live and also checks that no marketing wording leaks into the record.

## Tracing

`extract_vendor_traced` wraps the call in a `vendor_extraction` span (user `procurement-app`, session `vendor:<source>`, tags `vendor` and the run tag). It posts two scores: `schema_valid` and `missing_required_count`. The Langfuse judges only target the Maya and Webex spans, so Vendor traces carry these deterministic scores only.

## Tests

`tests/test_vendor.py` (23 tests, no network).
