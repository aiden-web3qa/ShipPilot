-- 在 pg_001.sql 初始化后的全新隔离库内运行。建议 psql -X -v ON_ERROR_STOP=1。
-- 这里以表所有者检查完整性。真实运行账号的权限、业务审计与多连接竞争需单独演练。
BEGIN;
SET LOCAL search_path = ship_p1, pg_catalog;
SET LOCAL app.tenant_id='demo';
INSERT INTO sale_order VALUES('demo','O-2601','DEMO','SHOP-A','EXT-O-01',1,clock_timestamp());
INSERT INTO parcel(tenant_id,package_id,order_id,carrier,tracking_no,source_version) VALUES('demo','P-01','O-2601','TEST','OUT-0081',1);
INSERT INTO parcel_line(tenant_id,package_line_id,order_id,package_id,sku_id,category,batch_id,unit,qty,reserved,consumed) VALUES('demo','L-01','O-2601','P-01','B01','BERRY','DEMO-1','BOX',1,0,0);
INSERT INTO return_case(tenant_id,return_id,platform,shop_id,external_return_no,order_id,kind,status,expected_tracking,reason_code)
 VALUES('demo','R-01','DEMO','SHOP-A','EXT-R-01','O-2601','RETURN_REFUND','WAIT_RETURN','["IN-9016"]','DEMO');
INSERT INTO station VALUES('demo','RC-02','W-1',repeat('a',64),'test-cert',true);
INSERT INTO custody(tenant_id,local_ticket_id,hand_off_id,station_id,slot,state,arrival_at)
 VALUES('demo','BOX-1','HAND-1','RC-02','A1','HELD',clock_timestamp()),
       ('demo','BOX-2','HAND-1','RC-02','A2','HELD',clock_timestamp());
DO $test$
DECLARE n integer;
BEGIN
 IF (SELECT count(*) FROM custody WHERE tenant_id='demo' AND hand_off_id='HAND-1')<>2 THEN RAISE EXCEPTION 'batch lost'; END IF;
 BEGIN
  INSERT INTO custody(tenant_id,local_ticket_id,hand_off_id,station_id,slot,state,arrival_at)
   VALUES('demo','BOX-1','HAND-2','RC-02','A3','HELD',clock_timestamp());
  RAISE EXCEPTION 'duplicate return box';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 -- 商品行申请一次，只能在余额充足时更新。真实代码与案件、明细、幂等、审计、事件同事务。
 UPDATE parcel_line SET reserved=reserved+1 WHERE tenant_id='demo' AND package_line_id='L-01'
  AND qty-reserved-consumed>=1;
 GET DIAGNOSTICS n = ROW_COUNT;
 IF n<>1 THEN RAISE EXCEPTION 'initial claim failed'; END IF;
 INSERT INTO return_line VALUES('demo','R-01','O-2601','L-01',1,1,0,0);
 UPDATE parcel_line SET reserved=reserved+1 WHERE tenant_id='demo' AND package_line_id='L-01'
  AND qty-reserved-consumed>=1;
 IF FOUND THEN RAISE EXCEPTION 'last item claimed twice'; END IF;
 BEGIN
  UPDATE parcel_line SET reserved=2 WHERE tenant_id='demo' AND package_line_id='L-01';
  RAISE EXCEPTION 'missing stock check';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
  INSERT INTO parcel(tenant_id,package_id,order_id,carrier,tracking_no,source_version) VALUES('other','P-02','O-2601','TEST','X',1);
  RAISE EXCEPTION 'tenant crossing';
 EXCEPTION WHEN foreign_key_violation THEN NULL; END;
 BEGIN
  INSERT INTO sale_order VALUES('demo','O-2602','DEMO','SHOP-A','EXT-O-01',1,clock_timestamp());
  RAISE EXCEPTION 'external key collision';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 -- 第一次撤销释放剩余份额，第二次对同一行更新零条。按原单行有序加锁后调用。
 FOR i IN 1..2 LOOP
   WITH prior AS (
    SELECT package_line_id,reserved FROM return_line WHERE tenant_id='demo' AND return_id='R-01'
     AND reserved>0 ORDER BY package_line_id FOR UPDATE
   ), freed AS (
    UPDATE return_line r SET released=r.released+p.reserved,reserved=0 FROM prior p
     WHERE r.tenant_id='demo' AND r.return_id='R-01' AND r.package_line_id=p.package_line_id
     RETURNING r.package_line_id,p.reserved AS amount
   )
   UPDATE parcel_line l SET reserved=l.reserved-f.amount FROM freed f
     WHERE l.tenant_id='demo' AND l.package_line_id=f.package_line_id;
   GET DIAGNOSTICS n = ROW_COUNT;
   IF n<>2-i THEN RAISE EXCEPTION 'release count %',n; END IF;
 END LOOP;
 UPDATE return_case SET version=version+1,status='CANCELLED' WHERE tenant_id='demo' AND return_id='R-01' AND version=1;
 IF NOT FOUND THEN RAISE EXCEPTION 'missing version'; END IF;
 UPDATE return_case SET version=version+1 WHERE tenant_id='demo' AND return_id='R-01' AND version=1;
 IF FOUND THEN RAISE EXCEPTION 'stale case accepted'; END IF;
 BEGIN
  INSERT INTO export_job(tenant_id,export_id,return_id,case_version,version,snapshot_id,snapshot,purpose,status,blocking_reasons)
   VALUES('demo','00000000-0000-4000-8000-000000000001','R-01',2,1,'00000000-0000-4000-8000-000000000002','{}','SUBMISSION','READY','[]');
  RAISE EXCEPTION 'missing published artifact';
 EXCEPTION WHEN check_violation THEN NULL; END;
END $test$;
SELECT 'PASS' AS contract_check, l.reserved, r.released, c.status, c.version
 FROM parcel_line l JOIN return_line r USING(tenant_id,package_line_id)
 JOIN return_case c USING(tenant_id,return_id) WHERE c.tenant_id='demo' AND c.return_id='R-01';
ROLLBACK;
