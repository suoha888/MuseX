# Credits and third-party services

## Code

All code in this repository was written for this project, and no third-party
source code is vendored, copied or bundled. The Python modules, tests, skill
definition and scripts are part of this repository and carry its licence.

## Third-party services reached at runtime

The tool does not own any of the data it reads: it queries public endpoints
operated by other parties. Each one has its own terms of service, its own
availability and its own rate limits, and none of them is affiliated with this
project. `python3 -m xread status` reports which of them answer right now.

| Service | Used for |
|---|---|
| `api.fxtwitter.com` (FxEmbed / fxtwitter) | post records, timelines, conversations, profiles, follower lists |
| `api.vxtwitter.com` | post records (independent mirror) |
| `cdn.syndication.twimg.com`, `x.com` logged-out status pages | post structure and the long-form text embedded in the page |
| `publish.twitter.com` (redirects to `publish.x.com`) | oembed fallback for post text |
| Nitter community instances | keyword search over X (volunteer-run hosts; availability varies) |
| `html.duckduckgo.com`, `www.startpage.com` | keyword search over X through a web index |
| `api.tavily.com` (key-less mode) | keyword search over X through a web index |
| `api.you.com` (hosted MCP, free tier) | keyword search over X through a web index |
| `mcp.exa.ai` (anonymous MCP) | semantic index, mapped back to X posts |
| a local SearXNG instance, if you run one | meta-search over X |
| `trends24.in`, `getdaytrends.com` | trending topics |
| `newsnow.busiyi.world` | Chinese platform hot lists |
| `pbs.twimg.com`, `video.twimg.com` | media files, when you ask for them |
| `api.x.ai` **or** `grok.com` | the optional Grok channel, only when you configure a credential |

## Data and content

Post text, media and profile data belong to their authors and to the platform.
This project reads public content for the operator's own use: it does not
re-publish, re-host or redistribute what it fetches, and it writes fetched media
only to a local directory the operator names.

## Licence

MIT. See [`LICENSE`](LICENSE).
