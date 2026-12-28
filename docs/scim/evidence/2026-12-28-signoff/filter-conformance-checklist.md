# Filter conformance checklist (AC3)

Source: `filter-conformance.json` (observed). `Expected` is derived from the resources created in the same capture.

| Transaction | Resource | Filter | Status | totalResults | Resource ids / scimType | Result |
|---|---|---|---|---|---|---|
| `filter.users.userName-eq` | Users | `userName eq "scim-ac-e7b1ab23-f1@example.com"` | 200 | 1 | 00000000-0000-4000-8000-b6f7d15483c5 | as expected |
| `filter.users.id-eq` | Users | `id eq "00000000-0000-4000-8000-bee2bb031b03"` | 200 | 1 | 00000000-0000-4000-8000-bee2bb031b03 | as expected |
| `filter.users.externalId-eq` | Users | `externalId eq "scim-ac-e7b1ab23-ext-f3"` | 200 | 1 | 00000000-0000-4000-8000-ee3a300c5892 | as expected |
| `filter.users.userName-co` | Users | `userName co "e7b1ab23-f"` | 200 | 3 | 00000000-0000-4000-8000-b6f7d15483c5, 00000000-0000-4000-8000-bee2bb031b03, 00000000-0000-4000-8000-ee3a300c5892 | as expected |
| `filter.users.emails.value-eq` | Users | `emails.value eq "scim-ac-e7b1ab23-f2@example.com"` | 200 | 1 | 00000000-0000-4000-8000-bee2bb031b03 | as expected |
| `filter.users.userName-eq-and-active` | Users | `userName eq "scim-ac-e7b1ab23-f1@example.com" and active eq true` | 200 | 1 | 00000000-0000-4000-8000-b6f7d15483c5 | as expected |
| `filter.users.userName-eq-and-active.deactivated-excluded` | Users | `userName eq "scim-ac-e7b1ab23-f3@example.com" and active eq true` | 200 | 0 | (none) | as expected |
| `filter.users.userName-eq.no-match` | Users | `userName eq "scim-ac-e7b1ab23-nobody@example.com"` | 200 | 0 | (none) | as expected |
| `filter.groups.displayName-eq` | Groups | `displayName eq "scim-ac-e7b1ab23-group-fg1"` | 200 | 1 | 00000000-0000-4000-8000-ad031205e38e | as expected |
| `filter.groups.id-eq` | Groups | `id eq "00000000-0000-4000-8000-84395143c4ab"` | 200 | 1 | 00000000-0000-4000-8000-84395143c4ab | as expected |
| `filter.groups.externalId-eq` | Groups | `externalId eq "scim-ac-e7b1ab23-ext-group-fg1"` | 200 | 1 | 00000000-0000-4000-8000-ad031205e38e | as expected |
| `filter.users.unsupported.name.givenName-sw` | Users | `name.givenName sw "A"` | 400 | - | invalidFilter | as expected |
| `filter.users.unsupported.meta.lastModified-gt` | Users | `meta.lastModified gt "2026-01-01T00:00:00Z"` | 400 | - | invalidFilter | as expected |
| `filter.users.unsupported.userName-gt` | Users | `userName gt "x"` | 400 | - | invalidFilter | as expected |
| `filter.groups.unsupported.name.givenName-sw` | Groups | `name.givenName sw "A"` | 400 | - | invalidFilter | as expected |
| `filter.groups.unsupported.meta.lastModified-gt` | Groups | `meta.lastModified gt "2026-01-01T00:00:00Z"` | 400 | - | invalidFilter | as expected |
| `filter.groups.unsupported.userName-gt` | Groups | `userName gt "x"` | 400 | - | invalidFilter | as expected |

The `userName gt "x"` row on Groups was refused because `userName` is not a Group filter attribute, not because of the `gt` operator. The operator refusal is shown by the Users row only.

## Pagination

Filter `userName co "<run>-f"`, three matching users. Advertised `filter.maxResults` is 100.

| Request | Status | totalResults | itemsPerPage | startIndex | Note |
|---|---|---|---|---|---|
| `startIndex=1&count=2` | 200 | 3 | 2 | 1 |  |
| `startIndex=3&count=2` | 200 | 3 | 1 | 3 |  |
| `startIndex=4&count=2` | 200 | 3 | 0 | 4 |  |
| `count=100` | 200 | 3 | 3 | 1 |  |
| `count=101` | 400 | - | - | - | count: Input should be less than or equal to 100 |
| `count=1000` | 400 | - | - | - | count: Input should be less than or equal to 100 |
| `count=0` | 400 | - | - | - | count: Input should be greater than or equal to 1 |
| `startIndex=0` | 400 | - | - | - | startIndex: Input should be greater than or equal to 1 |

No page was larger than 100. This is weak evidence: only three users matched, so a full page was never produced. Deviation from RFC 7644 section 3.4.2.4. This is outside the AC3 wording: `count` above the maximum is refused with 400 instead of capped, and `count=0` and `startIndex=0` are refused with 400 instead of being accepted.
