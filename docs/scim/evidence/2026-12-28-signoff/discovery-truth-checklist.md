# Discovery truth checklist (AC7)

Source: `discovery.json`, then the named captures (all observed).

| Advertised | Exercised by | Observed | Result |
|---|---|---|---|
| `patch.supported` true | `patch-conformance.json` | 200 on each supported PATCH form | holds |
| `filter.supported` true | `filter-conformance.json` | 200 with the expected resources | holds |
| `filter.maxResults` 100 | `filter-conformance.json` `page.count100`, `page.count101` | 100 accepted, 101 refused with 400; only 3 matching users existed, so a full page of 100 was not observed | enforced on the request |
| bearer `authenticationSchemes` | every authenticated capture; `front-door.json` | 200 with the token, 401 without | holds |
| `bulk.supported` false | `discovery-truth-probes.json` `probe.bulk` | 404 SCIM error | holds |
| `changePassword.supported` false | `probe.change-password` | 400 `invalidPath` SCIM error | holds |
| `sort.supported` false | `probe.sort.ascending` (`sortBy`, `sortOrder`) | **200, parameters ignored, no SCIM error** | **fails AC7 point 4** |
| `etag.supported` false | `probe.etag.patch-with-bogus-if-match`, `probe.etag.get-after` | **200 and the write applied despite a non-matching `If-Match`; no SCIM error** | **fails AC7 point 4** |

RFC 7644 allows a server to ignore `sortBy` when sorting is unsupported. The contract is stricter than that, and this file applies the contract.

Other checks: the User schema marks `userName` required and the Group schema marks `displayName` required; both list `externalId`; ResourceTypes give `/Users` and `/Groups`; no discovery response set a cookie; each discovery endpoint returned 401 without a token (`front-door.json`).
