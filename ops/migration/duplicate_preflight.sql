-- Duplicate preflight for the LiteLLM 1.77.7 -> 1.106.0 unique-key changes.
-- Read-only. Run BEFORE migrating, against the database/schema about to change.
-- Table names are unqualified on purpose: the CALLER names the schema through the session's search_path
-- (production: litellm, the staging stack: public), because a bare session resolves names in public:
--   PGOPTIONS="-c search_path=litellm" psql -X -q -A -t -v ON_ERROR_STOP=1 -f duplicate_preflight.sql
-- (-q keeps command tags out of the output, so "no rows" really means nothing found; the acceptance test
-- passes the schema the same way. ops/rollout/cutover.py does not run this file: its migrate_unique_preflight
-- gate builds schema-qualified queries from the target Prisma schema.) One output row per finding:
--   table_name | severity | duplicate_groups | duplicate_rows
-- No rows means nothing found. Any `blocking` row must stop the cutover.
--
-- blocking: LiteLLM_PromptTable. Every legacy row receives version=1 and
--   environment='development' (NOT NULL defaults), so a repeated prompt_id
--   collides on the new unique(prompt_id, version, environment).
-- legacy_duplicate_kept: Daily{User,Team,Tag}Spend. Groups repeated on the old
--   key with every column non-NULL. They cannot block the migration because every
--   legacy row gets endpoint NULL and PostgreSQL unique indexes treat NULLs as
--   distinct, so the new 7-column index never sees them; the rows are kept
--   untouched. On a healthy 1.77.7 database the old unique index forbids them, so
--   a row here means the old index is missing (schema drift): investigate it.
SELECT 'LiteLLM_PromptTable' AS table_name, 'blocking' AS severity,
       count(*) AS duplicate_groups, sum(n) AS duplicate_rows
FROM (SELECT count(*) AS n FROM "LiteLLM_PromptTable" GROUP BY prompt_id HAVING count(*) > 1) d
HAVING count(*) > 0
UNION ALL
SELECT 'LiteLLM_DailyUserSpend', 'legacy_duplicate_kept', count(*), sum(n)
FROM (SELECT count(*) AS n FROM "LiteLLM_DailyUserSpend"
      WHERE user_id IS NOT NULL AND model IS NOT NULL AND custom_llm_provider IS NOT NULL AND mcp_namespaced_tool_name IS NOT NULL
      GROUP BY user_id, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name HAVING count(*) > 1) d
HAVING count(*) > 0
UNION ALL
SELECT 'LiteLLM_DailyTeamSpend', 'legacy_duplicate_kept', count(*), sum(n)
FROM (SELECT count(*) AS n FROM "LiteLLM_DailyTeamSpend"
      WHERE team_id IS NOT NULL AND model IS NOT NULL AND custom_llm_provider IS NOT NULL AND mcp_namespaced_tool_name IS NOT NULL
      GROUP BY team_id, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name HAVING count(*) > 1) d
HAVING count(*) > 0
UNION ALL
SELECT 'LiteLLM_DailyTagSpend', 'legacy_duplicate_kept', count(*), sum(n)
FROM (SELECT count(*) AS n FROM "LiteLLM_DailyTagSpend"
      WHERE tag IS NOT NULL AND model IS NOT NULL AND custom_llm_provider IS NOT NULL AND mcp_namespaced_tool_name IS NOT NULL
      GROUP BY tag, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name HAVING count(*) > 1) d
HAVING count(*) > 0;
