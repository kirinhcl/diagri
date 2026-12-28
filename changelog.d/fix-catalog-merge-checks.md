### Fixed

- Confirming a catalog proposal that passes the field checks but does not fit the catalog as a
  whole is refused as an invalid proposal that names the broken rule, not as an ID already in
  use. The proposal stays waiting.
- A confirmed local catalog entry whose unit would leave one of the catalog's unit terms unused
  is left out of the catalog and shown as a conflict, as for any other broken catalog rule.
