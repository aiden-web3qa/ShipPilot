-- Execute as ship_api inside an authorized transaction with tenant scope and search path already set.
SELECT p.order_id,p.package_line_id,p.qty,p.reserved,p.consumed,
       p.qty-p.reserved-p.consumed AS remaining,
       coalesce(sum(l.reserved),0) AS case_reserved,coalesce(sum(l.consumed),0) AS case_consumed
FROM parcel_line p LEFT JOIN return_line l USING (tenant_id,order_id,package_line_id)
GROUP BY p.tenant_id,p.order_id,p.package_line_id,p.qty,p.reserved,p.consumed
HAVING p.reserved<>coalesce(sum(l.reserved),0) OR p.consumed<>coalesce(sum(l.consumed),0)
    OR p.qty<p.reserved+p.consumed;
