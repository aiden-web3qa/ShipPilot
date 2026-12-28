-- Optional order dossiers. The two historical schemas and COPY layouts stay unchanged.
create schema ship_dossier;
revoke all on schema ship_dossier from public;
set local search_path=ship_dossier,pg_catalog;
create table dossier_config(
 version int primary key check(version=1), script text not null, layout text not null
);
create table dossier_event(
 source text not null check(source in ('SIM','DESK')),
 oid text not null, version int not null check(version>0), cid text not null,
 command uuid not null unique, actor text not null,
 action text not null check(action in ('prepare','seal','release','submit','judge','request','approve','reject','withdraw','export')),
 at timestamptz not null, request_hash text not null, body jsonb not null,
 parent text not null, checksum text not null, primary key(source,oid,version)
);
create unique index dossier_parcel on dossier_event((body->>'parcel')) where action='prepare';
create unique index dossier_attempt on dossier_event((body->>'attempt')) where action='seal';
create unique index dossier_receipt on dossier_event((body->>'receipt')) where action='seal';
create index dossier_recent on dossier_event(at desc);
create table dossier_file(
 command uuid not null references dossier_event(command), name text not null,
 value bytea not null check(octet_length(value)>0), primary key(command,name)
);
set local search_path=ship_p1,pg_catalog;
