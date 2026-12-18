"""USAC E-Rate Form 470 ingestor (read-only, USAC Open Data).

Kept import-free so `scanner.leads` and `scanner.scoring` can name the source
without pulling in the database or HTTP client.
"""

SOURCE = "erate"
FORM_TYPE = "E-Rate Form 470"
