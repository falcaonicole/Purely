-- Upgrade the 0001 baseline or its documented variant with additive_name.
-- Unique index creation intentionally aborts the whole migration on collisions.
BEGIN;
SET LOCAL search_path = pg_catalog, public;

CREATE FUNCTION public.yp_ingredient_key(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
    WITH cleaned AS (
        SELECT btrim(regexp_replace(regexp_replace(lower(value),
            '[(]\s*[0-9]+([.][0-9]+)?\s*%\s*[)]|[0-9]+([.][0-9]+)?\s*%', ' ', 'g'),
            '\s+', ' ', 'g')) AS name
    )
    SELECT regexp_replace(name,
        '^(?:(?:ins|e) *[-:]? *)?([1-9][0-9]{2,3}) *([a-z]?)(?: *[(] *([ivxlcdm]+|[0-9]+) *[)])?$',
        CASE WHEN strpos(name, '(')>0 THEN '\1\2(\3)' ELSE '\1\2' END)
    FROM cleaned
$$;

ALTER TABLE public.ingredients_alias RENAME TO ingredient_alias;
ALTER INDEX public.ingredients_alias_ing_idx RENAME TO ingredient_alias_ing_idx;
DROP INDEX public.ingredients_alias_name_ing_uq;
CREATE UNIQUE INDEX ingredient_alias_name_uq ON public.ingredient_alias (public.yp_ingredient_key(alias_name));
ALTER TABLE public.ingredient_alias DROP CONSTRAINT ingredients_alias_alias_name_check;
ALTER TABLE public.ingredient_alias ADD CONSTRAINT ingredient_alias_valid CHECK (public.yp_ingredient_key(alias_name) <> '');
DROP INDEX public.ingredients_name_uq;
CREATE UNIQUE INDEX ingredients_name_uq ON public.ingredients (public.yp_ingredient_key(ing_standard_name));

ALTER TABLE public.ins_registry ALTER COLUMN ing_id DROP NOT NULL;
ALTER TABLE public.ins_registry ADD COLUMN IF NOT EXISTS additive_name text;
-- Preserve existing curated names. Only the older executable baseline lacks them.
UPDATE public.ins_registry r SET additive_name = CASE
    WHEN right(lower(i.ing_standard_name),length(r.ins_code)+3) = ' (' || r.ins_code || ')'
    THEN left(i.ing_standard_name, -length(r.ins_code)-3)
    ELSE i.ing_standard_name END
FROM public.ingredients i WHERE r.ing_id=i.ing_id AND r.additive_name IS NULL;
ALTER TABLE public.ins_registry ALTER COLUMN additive_name SET NOT NULL;
ALTER TABLE public.ins_registry ADD CONSTRAINT ins_additive_valid CHECK (public.yp_ingredient_key(additive_name) <> '');
CREATE INDEX ins_additive_name_idx ON public.ins_registry (public.yp_ingredient_key(additive_name));
ALTER TABLE public.ins_registry DROP CONSTRAINT ins_registry_ins_code_check;
ALTER TABLE public.ins_registry DROP CONSTRAINT ins_registry_ins_code_key;
ALTER TABLE public.ins_registry ADD CONSTRAINT ins_registry_ins_code_check CHECK
    (public.yp_ingredient_key(ins_code) ~ '^[1-9][0-9]{2,3}[a-z]?([(]([ivxlcdm]+|[0-9]+)[)])?$' AND strpos(ins_code,'%')=0);
CREATE UNIQUE INDEX ins_code_uq ON public.ins_registry (public.yp_ingredient_key(ins_code));
COMMIT;
