-- WH1 rehearsal ledger. Parent tables precede dependants for streamed restore.
create schema ship_trade;
revoke all on schema ship_trade from public;
set local search_path=ship_trade,pg_catalog;

create table trade_config(
  version int primary key check(version=1),
  script text not null, layout text not null,
  seed int not null check(seed between 1 and 999999),
  end_day date not null, volume int not null check(volume in (1000,100000))
);
create table trade_shop(
  id int primary key check(id between 1 and 5), name text unique not null
);
create table trade_sku(
  id int primary key check(id between 1 and 200),
  name text not null, origin text not null, grams int not null check(grams>0),
  cents int not null check(cents>0), chilled boolean not null
);
create table trade_buyer(
  id int primary key, region text not null
);
create table trade_staff(
  id int primary key check(id between 1 and 30),
  badge text unique not null, duty text not null check(duty in ('shipping','returns','service','risk','manage'))
);
create table trade_order(
  id int primary key check(id between 1 and 99999999),
  shop int not null references trade_shop,
  buyer int not null references trade_buyer,
  ordered timestamptz not null,
  cents int not null check(cents>0),
  state text not null check(state in ('WAIT','SHIPPED','SIGNED')),
  revision int not null default 1 check(revision>0),
  manual boolean not null default false
);
create index trade_order_recent on trade_order(ordered desc,id desc);
create index trade_shop_recent on trade_order(shop,ordered desc,id desc);
create index trade_buyer_recent on trade_order(buyer,ordered desc,id desc);
create index trade_state_recent on trade_order(state,ordered desc,id desc);
create table trade_line(
  oid int not null references trade_order,
  sku int not null references trade_sku,
  quantity int not null check(quantity between 1 and 20),
  batch text not null, primary key(oid,sku)
);
create index trade_sku_sales on trade_line(sku,oid);
create table trade_shipment(
  oid int primary key references trade_order, staff int not null references trade_staff,
  carrier text not null, tracking text not null unique,
  sent timestamptz not null, signed timestamptz,
  net int not null check(net>0), wrap int not null check(wrap>0), ice int not null check(ice>=0),
  check(signed is null or signed>=sent)
);
create table trade_case(
  id int primary key check(id between 1 and 99999999),
  oid int not null references trade_order, staff int not null references trade_staff,
  opened timestamptz not null, cents int not null check(cents>0),
  kind text not null check(kind in ('RETURN','REFUND')),
  scenario text not null check(scenario in ('SHORT','SWAP','BRUISE','ONLY','REPEAT','SHADOW','PARTIAL','MIXED')),
  state text not null check(state in ('OPEN','RECEIVED','REVIEWED')),
  reviewed timestamptz, reviewer int references trade_staff,
  check((state='REVIEWED')=(reviewed is not null) and (reviewed is null)=(reviewer is null)),
  check(reviewed>=opened),check(kind='RETURN' or state<>'RECEIVED')
);
create index trade_case_order on trade_case(oid,id);
create index trade_case_reason on trade_case(scenario,oid);
create index trade_case_queue on trade_case(state,oid);
create table trade_intake(
  cid int primary key references trade_case, staff int not null references trade_staff,
  tracking text not null unique, arrived timestamptz not null,
  net int not null check(net>=0), wrap int not null check(wrap>0),
  other int not null check(other>=0), condition text not null
);
create table trade_event(
  command uuid primary key, actor text not null, digest text not null,
  action text not null, stamp timestamptz not null default clock_timestamp(),
  oid int references trade_order, cid int references trade_case, result jsonb not null
);
create index trade_event_order on trade_event(oid,stamp);
