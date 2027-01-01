-- Keep each resolved ingredient once, in first appearance order.
BEGIN;
WITH first_positions AS (
    SELECT p.prd_id, x.ing_id, min(x.pos) AS pos
    FROM public.products p
    CROSS JOIN LATERAL unnest(p.ingredients_id_list) WITH ORDINALITY x(ing_id, pos)
    GROUP BY p.prd_id, x.ing_id
), compact AS (
    SELECT prd_id, array_agg(ing_id ORDER BY pos) AS ids,
           array_agg((pos - 1)::int ORDER BY pos) AS indexes
    FROM first_positions
    GROUP BY prd_id
), changed AS (
    UPDATE public.products p
    SET ingredients_id_list = c.ids, updated_at = statement_timestamp()
    FROM compact c
    WHERE p.prd_id = c.prd_id AND cardinality(p.ingredients_id_list) > cardinality(c.ids)
    RETURNING p.prd_id, c.indexes
)
-- Keep the matching zero-based label indexes for each request, including aliases.
UPDATE public.request_details r
SET input_json = jsonb_set(r.input_json, '{label,ingredient_order}', (
        SELECT jsonb_agg(r.input_json->'label'->'ingredient_order'->idx ORDER BY idx)
        FROM unnest(c.indexes) AS i(idx)
    )),
    updated_at = statement_timestamp()
FROM changed c
WHERE r.prd_id = c.prd_id AND jsonb_typeof(r.input_json->'label'->'ingredient_order') = 'array';
COMMIT;
