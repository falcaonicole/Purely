-- From the repository root, after schema setup, run as a trusted importer:
-- psql -X -d YoursPurely -f sql/07_load_ins_registry.sql
\set ON_ERROR_STOP on
BEGIN;

CREATE TEMP TABLE ins_import (
    ins_code text NOT NULL,
    additive_name text NOT NULL,
    ing_functional_class text
) ON COMMIT DROP;

-- psql reads this path relative to the directory where it was started.
\copy ins_import (ins_code, additive_name, ing_functional_class) FROM 'resources/ins_registry.csv' WITH (FORMAT csv, HEADER MATCH, ENCODING 'UTF8')

DO $$
BEGIN
    IF (SELECT count(*) <> 674 OR count(DISTINCT public.yp_ingredient_key(ins_code)) <> 674
        FROM ins_import) THEN
        RAISE EXCEPTION 'Expected 674 rows with distinct INS codes.';
    END IF;
    IF EXISTS (
        SELECT 1 FROM ins_import
        CROSS JOIN LATERAL unnest(string_to_array(ing_functional_class, ',')) AS f(class_name)
        GROUP BY ins_code, lower(btrim(class_name))
        HAVING count(*) > 1 OR lower(btrim(class_name)) = ''
    ) THEN
        RAISE EXCEPTION 'Duplicate or empty functional class within an INS entry.';
    END IF;
END;
$$;

-- A blank class field becomes an empty text array. Only new rows start unlinked.
INSERT INTO public.ins_registry AS target
    (ing_id, ins_code, additive_name, ing_functional_class, registry_version)
SELECT NULL, ins_code, additive_name,
       ARRAY(SELECT btrim(class_name)
             FROM unnest(string_to_array(ing_functional_class, ',')) AS f(class_name)),
       'CXG 36-1989-2025'
FROM ins_import
ON CONFLICT (public.yp_ingredient_key(ins_code)) DO UPDATE
SET additive_name = EXCLUDED.additive_name,
    ing_functional_class = EXCLUDED.ing_functional_class,
    registry_version = EXCLUDED.registry_version,
    updated_on = statement_timestamp()
WHERE (target.additive_name, target.ing_functional_class, target.registry_version)
      IS DISTINCT FROM (EXCLUDED.additive_name, EXCLUDED.ing_functional_class, EXCLUDED.registry_version);

COMMIT;

SELECT registry_version, count(*) AS registered_codes
FROM public.ins_registry
WHERE registry_version = 'CXG 36-1989-2025'
GROUP BY registry_version;
