//! Only a recent provider snapshot can establish idleness. All durations use
//! server time. No terminal output, shell process or user input is sampled.
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Observation {
    observer: Uuid,
    sample: Option<Sample>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Sample {
    stream: Uuid,
    seq: i64,
    revision: i64,
    state: String,
}

pub(super) fn observe(
    tx: &mut impl GenericClient,
    lease: Uuid,
    observation: Observation,
) -> Result<()> {
    let observer = observation.observer;
    ensure!(!observer.is_nil(), DENIED);
    if let Some(sample) = observation.sample {
        let Sample {
            stream,
            seq,
            revision,
            state,
        } = sample;
        ensure!(
            !stream.is_nil()
                && seq > 0
                && revision >= 0
                && matches!(state.as_str(), "idle" | "waiting" | "working" | "unknown"),
            DENIED
        );
        // seq is the bridge's monotonic clock. Older samples never advance
        // freshness. Revision changes include short turns between polls.
        let changed=tx.execute("UPDATE pilot.sessions SET
            idle_since=CASE WHEN $6='idle' THEN CASE WHEN observer=$2 AND activity_stream=$3
                AND activity_revision=$5 AND activity='idle' AND activity_at>now()-interval '25 seconds'
                THEN idle_since ELSE clock_timestamp() END END,
            idle_key=CASE WHEN $6='idle' THEN CASE WHEN observer=$2 AND activity_stream=$3
                AND activity_revision=$5 AND activity='idle' AND activity_at>now()-interval '25 seconds'
                THEN idle_key ELSE gen_random_uuid() END END,
            activity_at=clock_timestamp(),observer=$2,activity_stream=$3,activity_seq=$4,
            activity_revision=$5,activity=$6
            WHERE id=$1 AND (activity_seq IS NULL OR (activity_seq<$4
                AND (activity_stream<>$3 OR activity_revision<=$5)))",
            &[&lease,&observer,&stream,&seq,&revision,&state])?;
        if changed == 1 {
            return Ok(());
        }
        // Duplicate snapshots are expected if a manager checks twice before
        // the next sample. They cannot extend the reporting window.
        if tx
            .query_opt(
                "SELECT FROM pilot.sessions WHERE id=$1 AND observer=$2 AND activity_stream=$3
            AND activity_seq=$4 AND activity_revision=$5 AND activity=$6",
                &[&lease, &observer, &stream, &seq, &revision, &state],
            )?
            .is_some()
        {
            return Ok(());
        }
    }
    tx.execute(
        "UPDATE pilot.sessions SET activity='unknown',idle_since=NULL,idle_key=NULL,
        activity_at=NULL WHERE id=$1",
        &[&lease],
    )?;
    Ok(())
}

pub(super) fn capacity(tx: &mut impl GenericClient, capacity: i64) -> Result<bool> {
    Ok(tx
        .query_one(
            "SELECT count(*)<$1 FROM pilot.sessions WHERE state<>'closed'",
            &[&capacity],
        )?
        .get(0))
}

pub(super) fn candidate(
    tx: &mut impl GenericClient,
    capacity: i64,
    pressure: bool,
) -> Result<Option<(Uuid, Uuid)>> {
    if tx
        .query_opt(
            "SELECT FROM pilot.sessions WHERE state='draining' LIMIT 1",
            &[],
        )?
        .is_some()
    {
        return Ok(None);
    }
    let demand=tx.query_opt("SELECT FROM pilot.session_demand d JOIN pilot.workspaces w USING(context,generation)
        WHERE d.expires>clock_timestamp() AND w.route='pod'
        AND NOT EXISTS(SELECT FROM pilot.sessions s WHERE s.context=d.context AND state<>'closed') LIMIT 1",&[])?.is_some();
    let node = pressure
        && tx
            .query_opt(
                "SELECT FROM pilot.workspace_installation WHERE
        last_pressure_stop IS NULL OR last_pressure_stop<clock_timestamp()-interval '1 minute'",
                &[],
            )?
            .is_some();
    if !node && (!demand || self::capacity(tx, capacity)?) {
        return Ok(None);
    }
    Ok(tx.query_opt("SELECT s.id,s.idle_key FROM pilot.sessions s JOIN pilot.session_activity a USING(id)
        WHERE s.state='running' AND s.handle IS NULL AND s.expires>clock_timestamp()
        AND a.idle_start<=now()-interval '30 minutes' AND s.idle_key IS NOT NULL
        AND NOT EXISTS(SELECT FROM pilot.session_tickets t WHERE t.session_id=s.id AND t.expires>clock_timestamp())
        ORDER BY a.idle_start,s.id LIMIT 1 FOR UPDATE OF s",&[])?.map(|row|(row.get(0),row.get(1))))
}

pub(super) fn request(
    tx: &mut impl GenericClient,
    context: &str,
    generation: Uuid,
    capacity: i64,
) -> Result<Value> {
    tx.execute(
        "INSERT INTO pilot.session_demand(context,generation,expires)
       VALUES($1,$2,clock_timestamp()+interval '20 seconds') ON CONFLICT(context)
       DO UPDATE SET expires=excluded.expires,generation=excluded.generation",
        &[&context, &generation],
    )?;
    let pending = candidate(tx, capacity, false)?.is_some()
        || tx
            .query_opt(
                "SELECT FROM pilot.sessions WHERE state='draining' LIMIT 1",
                &[],
            )?
            .is_some();
    if !pending {
        tx.execute(
            "DELETE FROM pilot.session_demand WHERE context=$1",
            &[&context],
        )?;
    }
    Ok(json!({"state":if pending {"reclaiming"} else {"capacity"},"capacity":capacity}))
}

impl Sessions {
    pub(super) fn reclaim(
        &self,
        client: &mut Client,
        claim: Claim,
        key: Uuid,
        observation: Observation,
        pressure: bool,
    ) -> Result<Value> {
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        lifecycle::current(&mut tx, claim)?;
        observe(&mut tx, claim.lease, observation)?;
        let selected = candidate(&mut tx, self.current()?.config.capacity, pressure)?;
        let mut stopped = false;
        if selected == Some((claim.lease, key)) {
            stopped=tx.execute("UPDATE pilot.sessions SET state='draining',reason=CASE WHEN $3 THEN 'idle_pressure' ELSE 'idle_capacity' END
               WHERE id=$1 AND idle_key=$2 AND handle IS NULL AND state='running'
               AND activity_at>clock_timestamp()-interval '15 seconds'
               AND NOT EXISTS(SELECT FROM pilot.session_git g WHERE g.session_id=$1
                              AND g.state IN ('queued','claiming'))",&[&claim.lease,&key,&pressure])?==1;
            if stopped && pressure {
                tx.execute(
                    "UPDATE pilot.workspace_installation SET last_pressure_stop=clock_timestamp()",
                    &[],
                )?;
            }
        }
        tx.commit()?;
        Ok(json!({"draining":stopped}))
    }
}

pub(super) fn slots(tx: &mut impl GenericClient) -> Result<Value> {
    Ok(tx.query_one("SELECT coalesce(jsonb_agg(jsonb_build_object('context',s.context,
        'provider',s.provider,'lease',s.id,'state',s.state,'connected',s.handle IS NOT NULL,
        'model',a.model,'idle_since',a.idle_start,'eligible_at',a.idle_start+interval '30 minutes',
        'eligible',coalesce(a.idle_start<=now()-interval '30 minutes',false),
        'pending',(SELECT count(*) FROM pilot.session_reviews r WHERE r.session_id=s.id AND state='pending'))
        ORDER BY s.opened),'[]'::jsonb) FROM pilot.sessions s JOIN pilot.session_activity a USING(id)
        WHERE s.state<>'closed'",&[])?.get(0))
}
