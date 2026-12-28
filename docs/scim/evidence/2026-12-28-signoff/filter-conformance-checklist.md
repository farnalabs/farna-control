# Filter conformance checklist (AC3)

Source: `filter-conformance.json` (observed). `Expected` is derived from the resources created in the same capture.

| Transaction | Resource | Filter | Status | totalResults | Resource ids / scimType | Result |
|---|---|---|---|---|---|---|
| `filter.users.userName-eq` | Users | `userName eq "scim-ac-e7b1ab23-f1@example.com"` | 200 | 1 | df59b005-0c1e-4e3a-acef-30846be58694 | as expected |
| `filter.users.id-eq` | Users | `id eq "062f5f6f-6f8b-4451-9b69-ed133d2d66d1"` | 200 | 1 | 062f5f6f-6f8b-4451-9b69-ed133d2d66d1 | as expected |
| `filter.users.externalId-eq` | Users | `externalId eq "scim-ac-e7b1ab23-ext-f3"` | 200 | 1 | 8441ca6c-3110-4299-acea-617c61c947ee | as expected |
| `filter.users.userName-co` | Users | `userName co "e7b1ab23-f"` | 200 | 3 | df59b005-0c1e-4e3a-acef-30846be58694, 062f5f6f-6f8b-4451-9b69-ed133d2d66d1, 8441ca6c-3110-4299-acea-617c61c947ee | as expected |
| `filter.users.emails.value-eq` | Users | `emails.value eq "scim-ac-e7b1ab23-f2@example.com"` | 200 | 1 | 062f5f6f-6f8b-4451-9b69-ed133d2d66d1 | as expected |
| `filter.users.userName-eq-and-active` | Users | `userName eq "scim-ac-e7b1ab23-f1@example.com" and active eq true` | 200 | 1 | df59b005-0c1e-4e3a-acef-30846be58694 | as expected |
| `filter.users.userName-eq-and-active.deactivated-excluded` | Users | `userName eq "scim-ac-e7b1ab23-f3@example.com" and active eq true` | 200 | 0 | (none) | as expected |
| `filter.users.userName-eq.no-match` | Users | `userName eq "scim-ac-e7b1ab23-nobody@example.com"` | 200 | 0 | (none) | as expected |
| `filter.groups.displayName-eq` | Groups | `displayName eq "scim-ac-e7b1ab23-group-fg1"` | 200 | 1 | 02359fe4-b661-493b-9ea2-0573c0fb8a28 | as expected |
| `filter.groups.id-eq` | Groups | `id eq "3fc89d17-3b6a-4ee4-b0b3-dd965d5515f1"` | 200 | 1 | 3fc89d17-3b6a-4ee4-b0b3-dd965d5515f1 | as expected |
| `filter.groups.externalId-eq` | Groups | `externalId eq "scim-ac-e7b1ab23-ext-group-fg1"` | 200 | 1 | 02359fe4-b661-493b-9ea2-0573c0fb8a28 | as expected |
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

No page was larger than 100. This is weak evidence: only three users matched, so a full page was never produced. Deviation from RFC 7644 section 3.4.2.4, outside the AC3 wording: `count` above the maximum is refused with 400 instead of capped, and `count=0` and `startIndex=0` are refused with 400 instead of being accepted.
