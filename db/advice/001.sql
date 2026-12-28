-- Independent auxiliary record. These facts must never appear in the appeal bundle.
create schema ship_advice;
revoke all on schema ship_advice from public;
create table ship_advice.advice_config (
    id int primary key check(id=1), script text not null, layout text not null
);
create table ship_advice.advice_event (
    source text not null check(source in ('SIM','DESK')),
    oid text not null, cid text not null, seq int not null check(seq>0),
    job uuid not null, command uuid not null unique, actor text not null,
    action text not null check(action in ('start','finish','cancel','feedback')),
    at timestamptz not null, body jsonb not null,
    parent text not null, checksum text not null,
    primary key(source,oid,cid,seq),unique(job,action)
);
create index advice_rate on ship_advice.advice_event(at) where action='start' and body->>'mode'='CLOUD';
