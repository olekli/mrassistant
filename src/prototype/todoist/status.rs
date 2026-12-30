use super::*;

pub(in super::super) fn summary(tx: &mut impl GenericClient) -> Result<Option<Value>> {
    Ok(tx.query_opt("SELECT jsonb_build_object(
        'enabled',enabled,'problem',problem,'last_pull',last_pull,'last_push',last_push,
        'paused_until',CASE WHEN retry_after>now() THEN retry_after END,
        'overdue',enabled AND (retry_after IS NULL OR retry_after<now()) AND next_poll<now()-interval '3 minutes',
        'pending',q.pending+unseen.tasks,'oldest_pending',q.oldest,'held',q.held,
        'projects',q.projects,'sections',q.sections,'items',q.items,
        'reviews',(SELECT count(*) FROM pilot.todoist_reviews r JOIN pilot.issues i ON i.id=r.issue_id
            JOIN pilot.contexts c ON c.name=i.context AND NOT c.archived
            WHERE resolved_at IS NULL AND choice IS NULL),
        'reads',pulls,'full_reads',full_pulls,'batches',pushes,
        'requests_15m',(SELECT count(*) FROM unnest(attempts) t WHERE t>now()-interval '15 minutes'),
        'warnings',(SELECT coalesce(jsonb_agg(issues),'[]') FROM
            (SELECT l.context,l.problem,count(*) AS count,
             (array_agg('PILOT-'||i.number ORDER BY i.number) FILTER (WHERE i.number IS NOT NULL))[1:5] AS examples
             FROM pilot.todoist_links l JOIN pilot.contexts c ON c.name=l.context AND NOT c.archived
             LEFT JOIN pilot.issues i ON l.kind='item' AND i.id::text=l.local_id
             WHERE l.problem IS NOT NULL GROUP BY l.context,l.problem
             ORDER BY l.context,l.problem) issues))
        FROM pilot.todoist_account CROSS JOIN LATERAL (
          SELECT count(*) FILTER(WHERE pending_since IS NOT NULL) AS pending,min(pending_since) AS oldest,
             count(*) FILTER(WHERE l.problem IS NOT NULL) AS held,
             count(*) FILTER(WHERE kind='project' AND remote_id IS NOT NULL) AS projects,
             count(*) FILTER(WHERE kind='section' AND remote_id IS NOT NULL) AS sections,
             count(*) FILTER(WHERE kind='item' AND remote_id IS NOT NULL) AS items
          FROM pilot.todoist_links l JOIN pilot.contexts c ON c.name=l.context AND NOT c.archived
        ) q CROSS JOIN LATERAL (
          SELECT count(*) tasks FROM pilot.issues i JOIN pilot.contexts c ON c.name=i.context AND NOT c.archived
          LEFT JOIN pilot.todoist_links l ON l.kind='item' AND l.local_id=i.id::text
          WHERE i.merged_into IS NULL AND l.pending_since IS NULL AND l.problem IS NULL
          AND ((l.local_id IS NOT NULL AND i.revision IS DISTINCT FROM l.checked_version)
              OR (l.local_id IS NULL AND NOT i.completed AND i.route_message IS NULL AND i.clarification IS NULL))
        ) unseen WHERE activated IS NOT NULL",&[])?.map(|row|row.get(0)))
}

pub(super) fn operator(db: &mut Client) -> Result<Value> {
    let mut value = match summary(db)? {
        Some(health) => health,
        None => db.query_one("SELECT jsonb_build_object('enabled',false,'problem',problem,
              'paused_until',CASE WHEN retry_after>now() THEN retry_after END) FROM pilot.todoist_account",&[])?.get(0)
    };
    value["operations"] = db
        .query_one(
            "SELECT coalesce(jsonb_agg(report),'[]') FROM
        (SELECT id,kind,state,attempts,first_attempt,problem FROM pilot.todoist_writes
         WHERE state IN ('held','sent','accepted') ORDER BY first_attempt LIMIT 100) report",
            &[],
        )?
        .get(0);
    Ok(value)
}
