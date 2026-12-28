create schema ship_samples;
revoke all on schema ship_samples from public;
create table ship_samples.sample_config (
    singleton int primary key check(singleton=1), migration text not null, layout text not null
);
create table ship_samples.sample_item (
    sid text primary key, stamp text not null,
    kind text not null check(kind in ('REAL','DEMO')),
    stage text not null check(stage in ('SHIP','RETURN','SERVICE')),
    cohort text not null, partition_name text not null check(partition_name in ('DEV','TEST')),
    permit text not null, cloud boolean not null,
    fingerprint text unique not null, photo bytea,
    state text not null check(state in ('OPEN','SECOND','CONFLICT','READY','WITHDRAWN')),
    votes jsonb not null, truth jsonb, result jsonb, revision int not null check(revision>=1),
    check ((state='WITHDRAWN')=(photo is null)), check ((state='READY')=(truth is not null))
);
create index by_scope on ship_samples.sample_item(kind,partition_name,state,stamp);
create index by_cohort on ship_samples.sample_item(cohort);
create table ship_samples.sample_event (
    sid text not null references ship_samples.sample_item(sid), seq int not null, command text not null unique,
    actor text not null, action text not null, stamp text not null, request text not null,
    parent text not null, snapshot text not null, checksum text not null, primary key(sid,seq)
);
