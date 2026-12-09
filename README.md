# WasteNot — GITEX Hackathon 2026

WasteNot matches rescued food to recipients such as shelters, care homes and community fridges. Each match has to respect food-safety holding windows, dietary constraints and transit time.

All resources live in **us-west-2**. Resource names and IDs are stored in SSM Parameter Store under `/app/workshop/wastenot/`.

## Resources

| SSM parameter | Value | Description |
| - | - | - |
| `/app/workshop/wastenot/recipients-table` | `workshop-wastenot-recipients` | DynamoDB table of recipients |
| `/app/workshop/wastenot/knowledge-base-id` | `1G53NRESZD` | Bedrock Knowledge Base with food-safety and dietary rules |

The Knowledge Base data source (`MHJGPL05OR`) reads from `s3://workshop-wastenot-kb-189548467609-us-west-2/`, which holds two documents:

- `food-safety-guidelines.md`: safe holding times, handling, transport and refusal rules
- `dietary-and-impact.md`: dietary constraints, allergen handling, matching rules and impact formulas

## Recipients table

Read the table name from SSM, then scan the table:

```bash
T=$(aws ssm get-parameter --name /app/workshop/wastenot/recipients-table \
  --query Parameter.Value --output text --region us-west-2 --no-cli-pager)
aws dynamodb scan --table-name "$T" --region us-west-2 --no-cli-pager --output json
```

Every attribute is stored as a string (`S`), numeric fields included.

| Attribute | Example | Description |
| - | - | - |
| `recipient_id` | `REC-01` | Partition key |
| `name` | `Cedar Avenue Shelter` | Display name |
| `capacity` | `40` | Portions the recipient can receive |
| `need` | `25` | Portions the recipient currently needs |
| `dietary_needs` | `halal` | Dietary constraint to respect when matching |
| `latitude` / `longitude` | `24.7205` / `46.6815` | Location |
| `contact` | `shelter@example.org` | Contact email |

Current data:

| ID | Name | Capacity | Need | Dietary needs | Location (lat, lon) | Contact |
| - | - | - | - | - | - | - |
| REC-01 | Cedar Avenue Shelter | 40 | 25 | halal | 24.7205, 46.6815 | shelter@example.org |
| REC-02 | Elderly Home | 20 | 15 | low-salt | 24.7150, 46.6700 | home@example.org |
| REC-03 | Community Fridge | 15 | 10 | vegetarian | 24.7300, 46.6900 | fridge@example.org |

## Knowledge Base retrieval

Query the Knowledge Base with the Bedrock `retrieve` API:

```bash
KB=$(aws ssm get-parameter --name /app/workshop/wastenot/knowledge-base-id \
  --query Parameter.Value --output text --region us-west-2 --no-cli-pager)
aws bedrock-agent-runtime retrieve --knowledge-base-id "$KB" \
  --retrieval-query text="safe holding time for cooked rice dishes" \
  --region us-west-2 --no-cli-pager --output json
```

For this query, the top result is `food-safety-guidelines.md`, with a score of 0.79.

## Food safety reference

### Temperature danger zone

Bacteria grow fastest between about 5 °C and 60 °C. Keep cold food at or below 5 °C and hot food at or above 60 °C until handover.

### Safe holding time by type

| Food type | Room temperature | Refrigerated | Notes |
| - | - | - | - |
| Cooked rice and grain dishes | 4 hours | 1 day | Reheat thoroughly; discard if left warm too long |
| Cooked meat and poultry | 2 hours | 1 day | Keep separate from ready-to-eat items |
| Cooked seafood | 2 hours | 1 day | Higher spoilage risk; prioritize fast routes |
| Prepared vegetarian dishes | 4 hours | 2 days | |
| Dairy-based dishes and desserts | 2 hours | 1 day | Sensitive to temperature |
| Bread and baked goods | 1 to 2 days | 3 to 5 days | Keep dry |
| Fresh produce | n/a | 2 to 4 days | Inspect before matching |

The room-temperature figure is the total time the food has spent out of refrigeration. The clock does not restart at pickup.

### Handling and transport

- Match food to a recipient who can receive and serve it before the safe window closes.
- Prioritize the shortest-shelf-life and highest-risk items (meat, seafood, dairy) for the fastest routes.
- Keep raw and ready-to-eat items separate.
- Label each item with its type, the time it was cooked or chilled, and any allergens.
- **Transit time counts against the window.** Subtract the delivery time when deciding whether a match is feasible. For example, a meat dish with a two-hour window and 90 minutes already elapsed cannot take a 45-minute route.

### When to refuse a rescue

Do not rescue food that:

- has been held outside a safe temperature for longer than its window,
- shows spoilage (off smell, discoloration, mold),
- was previously served to customers or left on an open buffet past the window,
- has damaged or open packaging when it should be sealed,
- cannot reach a recipient and be served before its safe window closes.

## Dietary constraints

A recipient's `dietary_needs` must not be violated by the food's `dietary_info`. This is a hard rule.

| Constraint | Not allowed | Allowed |
| - | - | - |
| Halal | Pork, non-halal meat, alcohol as an ingredient | Halal meat, vegetarian, seafood |
| Vegetarian | Meat, poultry, fish | Dairy, eggs (unless stated otherwise), plant foods |
| Vegan | Any animal product including dairy, eggs, honey | Plant foods only |
| Low-salt | Heavily salted, brined, or cured dishes | Fresh or lightly seasoned dishes |
| Diabetic-friendly | High-sugar desserts and sweetened drinks | Balanced dishes, low added sugar |
| Gluten-free | Wheat, barley, rye, standard bread and pasta | Rice, naturally gluten-free dishes |

**Allergens:** flag nuts, peanuts, shellfish, eggs, milk, soy, wheat and sesame. If a recipient records an allergy, a matching allergen is a hard conflict. If allergen information is missing, do not assume the food is safe; note the uncertainty in the match.

## Matching rules

1. Reject any match where the food violates a recipient's dietary need or allergy.
2. Among the allowed matches, prefer a recipient who can receive and serve the food before its safe window closes.
3. Break ties by shortest travel distance, then by the greatest recorded `need`.

## Impact formulas

- **Meals rescued:** portions delivered. Report this first.
- **Cost avoided:** portions × 3.0 currency units per meal, unless another cost is given.
- **CO2 avoided:** portions × 2.5 kg CO2e.
- **Water avoided (optional):** portions × 1000 liters.

Example: delivering 40 portions of vegetarian rice to a shelter gives **40 meals rescued**, 120 currency units of cost avoided and 100 kg CO2e avoided.

## Extend and differentiate

Innovation is judged against the other teams building WasteNot. We pick a couple of these, guided by our impact claim.

### Raise the impact

- [ ] **Beat the clock:** weight each match by how much time is left before the food expires, so at-risk food goes out first.
- [ ] **Split a large donation:** when one recipient cannot take the full quantity, split it across two nearby recipients on one route.
- [ ] **Learn donor patterns:** use memory to recognize a donor's usual surplus and alert likely recipients before the listing arrives.

### Deepen the agentic behavior

- [ ] **Optimize the route:** order multiple drops with the Routes API to minimize total time, instead of taking the nearest first.
- [ ] **Handle a no-show:** if a driver declines, re-dispatch to the next available driver without human help.
- [ ] **Score the safety rule:** use an evaluation to confirm the agent never proposes a match with a dietary conflict.

### Regional relevance (10%)

- [ ] Send each party notifications in their own language. The shared interface is already bilingual and right-to-left.
- [ ] Apply halal and the other local dietary requirements from the Knowledge Base when matching.

## Demo script (3 minutes)

**Scenario:** at 7:45 pm a hotel kitchen has 40 portions of chicken biryani, cooked at 7:00 pm and containing nuts. Chef Layla is a persona, not a real person.

| Time | On screen | Judging criterion |
| - | - | - |
| 0:00–0:20 | Hook: "The UAE wasted 1.3 million tonnes of food last year, about 855 tonnes a day from restaurants and hotels. Tonight Chef Layla has 40 portions left and 2 hours to get them to people." | Customer impact |
| 0:20–0:40 | Layla posts the surplus in Arabic, in the right-to-left interface. | Regional relevance |
| 0:40–1:30 | The agent's reasoning, shown live (steps below). | Agentic depth |
| 1:30–2:10 | The agent dispatches a driver on a two-stop route that fits inside the 75 minutes. **The driver declines, and the agent re-dispatches to the next driver on its own.** It sends arrival times to the shelter in Arabic and to the Elderly Home in English. | Wow moment, innovation |
| 2:10–2:40 | Live impact tally: **40 meals rescued · 21.6 kg of food · 54 kg CO2e avoided.** | Measurable result |
| 2:40–3:00 | Closing claim: "Every evening, X meals that would have been binned now reach a shelter within the safe window." Then say what isn't built yet. | Honesty |

The agent's reasoning at 0:40–1:30:

1. Looks up the Knowledge Base: cooked meat is safe for 2 hours. 45 minutes have passed, so **75 minutes are left**.
2. Reads the recipients table.
3. ❌ **Rejects Community Fridge**: it is vegetarian and the dish is chicken.
4. ✅ Accepts Cedar Avenue Shelter: halal, needs 25.
5. ✅ Accepts Elderly Home: needs 15. The dish isn't heavily salted, so the low-salt constraint is met.
6. Flags the nuts. Neither recipient has a nut allergy.
7. **Splits the donation 25 + 15** onto one route.

### Build priority for the demo

1. **Must have:** the agent with the Knowledge Base and recipients-table tools, the dietary rejection, and the countdown-to-expiry check.
2. **Must have:** splitting one donation across two recipients.
3. **Should have:** a mock drivers table and a dispatch tool that handles a decline and re-dispatches.
4. **Nice to have:** bilingual notifications, and a two-stop route ordered with the Routes API. Without the Routes API, ordering the stops by distance is enough for the demo.

### Open issues

- **CO2 formula:** the demo uses `meals × 0.54 kg × 2.5 kg CO2e per kg`, which gives 54 kg for 40 meals, from `WasteNot-Facts.md`. The Knowledge Base uses 2.5 kg CO2e *per meal*, which gives 100 kg. Pick one and use it everywhere.
- **Location:** the recipient coordinates (24.72, 46.68) are in Riyadh, not Dubai. Either set the story in Riyadh or move the points before showing a map.
