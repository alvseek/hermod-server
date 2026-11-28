# Configuration for the local procedure bench

The [QA Compose file](../compose.yaml) supplies all runtime settings. No `.env` copy or real credentials are needed.

| Input | Source or purpose |
|---|---|
| `HERMOD_CONTENT_ROOTS` | The product image includes the project and wizard submodules. Initialize them in a fresh clone before building. |
| `HERMOD_QA_PORT` | Optional published loopback port, `8210` by default. Set it in the shell for both Compose and the smoke. The container still listens on port `8210`, and no issuer is configured. |
| `HERMOD_DB_URL` | A fixed container-loopback QA DSN satisfies startup validation. No database runs there. Store operations are outside this bench. |

Do not substitute a deployed DSN. Hosted settings are documented separately in the [server inventory](../../.env.example).
