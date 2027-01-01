-- Enforce one product per normalized full name. Existing duplicates abort the upgrade.
BEGIN;
SET LOCAL search_path = pg_catalog, public;

-- The search column drops pack sizes and sorts words. Identity retains both.
CREATE FUNCTION public.yp_product_name(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
    SELECT lower(btrim(regexp_replace(normalize(value, NFKC), '[[:space:]]+', ' ', 'g')))
$$;
CREATE UNIQUE INDEX products_prd_name_uq ON public.products (public.yp_product_name(prd_name));
COMMIT;
