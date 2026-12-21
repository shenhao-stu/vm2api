"""Rolling production-only relay observations. No session handles or payloads leave SQL."""
import json
from pathlib import Path
import sys


def sample(query, seats):
    if not seats or not all(type(i) is int and i > 0 for i in seats):
        raise ValueError("seat_ids_required")
    ids = ",".join(map(str, seats))
    return query("sub2api", f"""
        WITH turns AS (
            SELECT account_id, created_at, first_token_ms AS tt,
                coalesce(cache_read_tokens,0) AS rd, coalesce(cache_creation_tokens,0) AS cw,
                coalesce(input_tokens,0) AS inp, nullif(session_id,'') IS NOT NULL AND
                created_at - lag(created_at) OVER (
                    PARTITION BY account_id, api_key_id, session_id, model ORDER BY created_at,id
                ) < interval '1 hour' AS follow
            FROM usage_logs WHERE account_id IN ({ids}) AND created_at >= now()-interval '2 hours'
        ), samples AS (
            SELECT *, unnest(ARRAY['hour', CASE WHEN follow AND rd+cw+inp>=60000
                THEN 'large_follow' END, CASE WHEN created_at>=now()-interval '15 minutes'
                THEN 'quarter_hour' END]) AS bucket
            FROM turns WHERE created_at>=now()-interval '1 hour'
        ), errs AS (
            SELECT account_id, count(*) AS errors,
                   count(*) FILTER (WHERE status_code=426 OR upstream_status_code=426) AS upgrade_errors
            FROM ops_error_logs WHERE account_id IN ({ids}) AND created_at>=now()-interval '1 hour'
            GROUP BY account_id
        )
        SELECT a.id AS seat, coalesce(bucket, 'hour') AS period, count(s.account_id) AS n,
            count(tt) FILTER (WHERE tt>0) AS first_samples,
            percentile_disc(.95) WITHIN GROUP (ORDER BY tt) FILTER (WHERE tt>0) AS first_p95_ms,
            round(100.0*sum(rd)/nullif(sum(rd+cw+inp),0),2)::float AS cache_pct,
            count(*) FILTER (WHERE follow AND cw>=100000 AND cw>rd) AS large_writes,
            coalesce(e.errors,0) AS errors_hour, coalesce(e.upgrade_errors,0) AS upgrades_hour
        FROM accounts a LEFT JOIN samples s ON a.id=s.account_id AND s.bucket IS NOT NULL
            LEFT JOIN errs e ON e.account_id=a.id
        WHERE a.id IN ({ids})
        GROUP BY a.id, bucket, e.errors, e.upgrade_errors ORDER BY 1,2
    """)


if __name__ == "__main__":
    # Same host-local read helper as the reset-priority monitor.
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    import runtime
    print(json.dumps(sample(runtime.n.db, [int(arg) for arg in sys.argv[2:]]), allow_nan=False))
