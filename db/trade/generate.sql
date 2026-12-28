-- Parameters are loaded once from trade_config. No SQL is assembled from browser input.
set local search_path=ship_trade,pg_catalog;
set local timezone='Asia/Shanghai';
insert into trade_shop values (1,'果园直发店'),(2,'山货集市'),(3,'产地优选'),(4,'田间小铺'),(5,'四季生鲜');
insert into trade_staff
select i,'WH1-SIM-'||lpad(i::text,2,'0'),
 (array['shipping','returns','service','risk','manage'])[1+(i-1)/6]
from generate_series(1,30) i;
insert into trade_buyer
select i,(array['华东','华南','华中','西南','东北','西北','华北'])[1+((i*47+seed)%7)]
from trade_config,generate_series(1,volume*3/10) i;

-- Two hundred individually priced product specifications across twenty origins.
insert into trade_sku
select (p-1)*10+j,name,origin,grams,((price*grams+999)/1000+29)/10*10,chilled
from (values
 (1,'红富士苹果','陕西洛川',1090,false),(2,'冰糖心苹果','新疆阿克苏',1590,false),
 (3,'翠冠梨','浙江宁波',990,false),(4,'脐橙','江西赣州',890,false),
 (5,'猕猴桃','陕西周至',1490,false),(6,'阳光玫瑰葡萄','云南宾川',3290,true),
 (7,'蜜柚','福建平和',790,false),(8,'蜜桃','山东蒙阴',1390,true),
 (9,'小台芒','海南三亚',1390,false),(10,'砂糖橘','广西荔浦',990,false),
 (11,'红薯','福建漳浦',590,false),(12,'紫薯','山东临沂',790,false),
 (13,'铁棍山药','河南温县',1690,false),(14,'土豆','甘肃定西',480,false),
 (15,'板栗','河北迁西',1890,false),(16,'榛子','辽宁铁岭',5490,false),
 (17,'红枣','新疆若羌',2890,false),(18,'核桃','云南大理',2490,false),
 (19,'鲜玉米','吉林公主岭',950,true),(20,'莲藕','湖北洪湖',1150,false)
) as variety(p,name,origin,price,chilled)
cross join unnest(array[2500,1000,1500,2000,3000,3500,4000,4500,5000,6000]) with ordinality spec(grams,j);

create temporary table sim_line on commit drop as
select i,1+(i*17+seed+i/31)%5 shop,
 1+((case when i<=volume/10 and i%10=6 then i-1 else i end)*47+seed)%(volume*3/10) buyer,
 end_day-(case when i=1 then 179 when i>volume-180 then volume-i
   when i<=volume/10 then 8+(i*53+seed)%172
   when i%29=0 then 0 when i%17=0 then 1 else 4+(i*67+seed+i/11)%176 end)
 + time '01:00' + ((i*377+seed)%62400)*interval '1 second' as ordered,
 case when i=volume then 'WAIT' when i>=volume-2 then 'SHIPPED' when i>volume-180 then 'SIGNED'
      when i>volume/10 and i%29=0 then 'WAIT'
      when i>volume/10 and i%17=0 then 'SHIPPED' else 'SIGNED' end state,
 case when i=1 then 1 else 1+((i*73+seed+i/19+slot*37)%200) end sku,
 case when i=1 then 1 else 1+((i/3+seed+slot)%3) end quantity
from trade_config,generate_series(1,volume) i,
 lateral generate_series(0,case when i%13=0 then 2 when i%4=0 then 1 else 0 end) slot;

insert into trade_order(id,shop,buyer,ordered,cents,state)
select i,shop,buyer,ordered,sum(quantity*cents),state
from sim_line join trade_sku on trade_sku.id=sku group by i,shop,buyer,ordered,state order by i;
insert into trade_line
select i,sku,quantity,'B'||lpad(sku::text,3,'0')||'-'||to_char(ordered,'YYMM')
from sim_line order by i;
insert into trade_shipment
select o.id,1+o.id%6,(array['模拟速运','模拟快递','模拟冷链'])[case when cold then 3 else 1+o.id%2 end],
 'SIM-S'||lpad(o.id::text,8,'0'),ordered+interval '4 hours',
 case when state='SIGNED' then ordered+interval '34 hours'+(id%3)*interval '12 hours' end,
 grams,180+o.id%5*20,case when cold then 300 else 0 end
from trade_order o join (
 select oid,sum(quantity*grams) grams,bool_or(chilled) cold
 from trade_line join trade_sku s on sku=s.id group by oid
) q on q.oid=o.id where state<>'WAIT';

-- Every block contains two claims by a repeat customer and two partial claims on one order.
insert into trade_case
select j,o.id,13+j%6,created,
 case when scenario='PARTIAL' then cents/(case when j%10=8 then 4 else 3 end)
 when scenario='SHORT' then cents*2/5 else cents end,
 case when physical then 'RETURN' else 'REFUND' end,scenario,
 case when closed then 'REVIEWED' when physical then 'RECEIVED' else 'OPEN' end,
 case when closed then created+interval '4 days' end,case when closed then 19+j%6 end
from trade_config,generate_series(1,volume/10) j
join trade_order o on o.id=case when j%10=9 then j-1 else j end
join trade_shipment p on p.oid=o.id
cross join lateral (select (array['SHORT','SWAP','BRUISE','ONLY','REPEAT','REPEAT','SHADOW','PARTIAL','PARTIAL','MIXED'])[1+(j-1)%10] scenario,
 j%10 in (0,1,2,3) physical,(j/10)%3=2 closed,
 p.signed+interval '4 hours'+case when j%10=9 then interval '1 day' else interval '0' end created) v;

insert into trade_intake
select a.id,7+a.id%6,'SIM-R'||lpad(a.id::text,8,'0'),opened+interval '3 days',
 case scenario when 'SHORT' then p.net*3/5 when 'MIXED' then p.net-200 else p.net end,
 160,case scenario when 'MIXED' then 200 else 0 end,
 case scenario when 'SHORT' then '退回数量不足' when 'SWAP' then '品种与发货记录不符'
 when 'BRUISE' then '发出时完好，退回时有压痕' else '夹有其他物品' end
from trade_case a join trade_shipment p using(oid) where kind='RETURN';
