-- YoursPurely | Product and ingredient schema | PostgreSQL 16+ | Fresh database
-- Requires pg_trgm in public. Run once as the schema owner.
-- yp_ingredient_key is shared by lookup and uniqueness indexes.
-- The API and worker implement the write operations in app/db/.

BEGIN;
SET LOCAL search_path = pg_catalog, public;
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- 1. Row-local validation. These helpers read no tables.
CREATE FUNCTION public.yp_clean_list(items text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
    SELECT cardinality(items) = 0 OR
           (array_ndims(items) = 1 AND NOT EXISTS (
              SELECT 1 FROM unnest(items) AS t(v)
              WHERE v IS NULL OR v !~ '[^[:space:]]'
           ))
$$;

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

-- 2. Canonical ingredients, approved additive codes, aliases and current analyses.
CREATE TABLE public.ingredients (
    ing_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ing_standard_name text NOT NULL CHECK (ing_standard_name <> '' AND
        ing_standard_name !~ '^[[:space:]]|[[:space:]]$'),
    is_ing_analysed boolean NOT NULL DEFAULT false,
    last_analysis_date timestamptz,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);
CREATE UNIQUE INDEX ingredients_name_uq ON public.ingredients (public.yp_ingredient_key(ing_standard_name));
CREATE INDEX ingredients_idx ON public.ingredients (ing_id)
    WHERE is_active;

-- Only trusted importers create registry rows. Runtime roles may fill missing links.
CREATE TABLE public.ins_registry (
    ins_reg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ing_id bigint UNIQUE REFERENCES public.ingredients(ing_id) ON DELETE CASCADE,
    ins_code text NOT NULL CHECK
        (public.yp_ingredient_key(ins_code) ~ '^[1-9][0-9]{2,3}[a-z]?([(]([ivxlcdm]+|[0-9]+)[)])?$' AND strpos(ins_code,'%')=0),
    additive_name text NOT NULL CONSTRAINT ins_additive_valid CHECK (public.yp_ingredient_key(additive_name) <> ''),
    ing_functional_class text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(ing_functional_class)),
    registry_version text CHECK (registry_version ~ '[^[:space:]]'),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_on timestamptz NOT NULL DEFAULT statement_timestamp()
);

CREATE UNIQUE INDEX ins_code_uq ON public.ins_registry (public.yp_ingredient_key(ins_code));
CREATE INDEX ins_additive_name_idx ON public.ins_registry (public.yp_ingredient_key(additive_name));

CREATE TABLE public.ingredient_alias (
    alias_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ing_id bigint NOT NULL REFERENCES public.ingredients(ing_id) ON DELETE CASCADE,
    alias_name text NOT NULL CONSTRAINT ingredient_alias_valid CHECK (public.yp_ingredient_key(alias_name) <> '')
);
CREATE UNIQUE INDEX ingredient_alias_name_uq ON public.ingredient_alias (public.yp_ingredient_key(alias_name));
CREATE INDEX ingredient_alias_ing_idx ON public.ingredient_alias (ing_id);

-- 0..1 current analysis per ingredient. Classes here are inferred roles, separate
-- from the registered classes. Supply a complete replacement on every analysis.
CREATE TABLE public.ingredient_analysis (
    ing_id bigint PRIMARY KEY REFERENCES public.ingredients(ing_id) ON DELETE CASCADE,
    ing_usage text,
    ing_risks text,
    ing_diseases text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(ing_diseases)),
    related_study_links text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(related_study_links)),
    ing_health_category text CHECK (ing_health_category ~ '[^[:space:]]'),
    ing_functional_class text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(ing_functional_class)),
    llm text NOT NULL CHECK (llm ~ '[^[:space:]]'),
    confidence_score numeric(5,2) CHECK (confidence_score BETWEEN 0 AND 100),
    last_verified_at timestamptz,
    last_analysis_date timestamptz NOT NULL DEFAULT statement_timestamp(),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);

-- 3. One canonical product per full name. Conflicting formulations require review.
CREATE TABLE public.products (
    prd_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prd_name text NOT NULL CHECK (prd_name ~ '[^[:space:]]'),
    prd_type text,
    prd_image text,
    prd_brand text CHECK (prd_brand ~ '[^[:space:]]'),
    normalized_prd_name text,
    normalized_brand text,
    country text,
    fssai_license text,
    seller text,
    price numeric(12,2) CHECK (price >= 0 AND price <> 'NaN'::numeric),
    prd_size text,
    prd_serve_size text,
    shelf_life text,
    product_attributes jsonb NOT NULL DEFAULT '{}',
    prd_flags text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(prd_flags)),
    prd_processing_category text CHECK (prd_processing_category ~ '[^[:space:]]'),
    -- This is the only stored canonical product-to-ingredient ID list.
    -- Empty means no resolved IDs. Keep each ID once, in first appearance order.
    ingredients_id_list bigint[] NOT NULL DEFAULT '{}',
    allergens text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(allergens)),
    analysis_status text NOT NULL DEFAULT 'pending',
    prd_health_score numeric(5,2) CHECK (prd_health_score BETWEEN 0 AND 100),
    last_analysis_date timestamptz,
    last_enriched_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);
CREATE INDEX products_ingredients_gin ON public.products USING gin(ingredients_id_list);
CREATE INDEX products_name_idx ON public.products (normalized_prd_name);
CREATE INDEX products_brand_name_idx ON public.products (normalized_brand,normalized_prd_name);
CREATE INDEX products_name_trgm_idx ON public.products USING gin(normalized_prd_name public.gin_trgm_ops);
CREATE INDEX products_pending_idx ON public.products(updated_at,prd_id) WHERE analysis_status='pending';


-- The search column drops pack sizes and sorts words. Identity retains both.
CREATE FUNCTION public.yp_product_name(value text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
    SELECT lower(btrim(regexp_replace(normalize(value, NFKC), '[[:space:]]+', ' ', 'g')))
$$;
CREATE UNIQUE INDEX products_prd_name_uq ON public.products (public.yp_product_name(prd_name));

-- 4. Contaminants, clients and request processing.
CREATE TABLE public.contaminants (
    contaminant_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    contaminant_name text NOT NULL CHECK (contaminant_name ~ '[^[:space:]]'),
    contaminant_type text CHECK (contaminant_type ~ '[^[:space:]]'),
    contaminant_risks text,
    contaminant_diseases text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(contaminant_diseases)),
    contaminant_health_category text,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);
CREATE UNIQUE INDEX contaminants_name_uq ON public.contaminants(lower(btrim(contaminant_name)));

CREATE TABLE public.product_contaminants (
    prd_id bigint NOT NULL REFERENCES public.products(prd_id) ON DELETE CASCADE,
    contaminant_id bigint NOT NULL REFERENCES public.contaminants(contaminant_id) ON DELETE RESTRICT,
    related_study_links text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(related_study_links)),
    detection_status text NOT NULL DEFAULT 'unverified'
        CHECK (detection_status IN ('unverified','detected','not_detected','inconclusive')),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (prd_id,contaminant_id)
);
CREATE INDEX product_contaminants_reverse_idx ON public.product_contaminants(contaminant_id,prd_id);

-- Store a digest only. Check expiry/revocation before authenticating a request.
CREATE TABLE public.web_clients (
    web_client_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '[^[:space:]]'),
    expires_at timestamptz,
    revoked_at timestamptz,
    last_used_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    CHECK (expires_at IS NULL OR expires_at>created_at)
);

-- A request can precede product resolution. Redact secrets before storing payloads.
CREATE TABLE public.request_details (
    request_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    web_client_id bigint NOT NULL REFERENCES public.web_clients(web_client_id) ON DELETE RESTRICT,
    job_id text CHECK (job_id ~ '[^[:space:]]'),
    input_json jsonb NOT NULL CHECK (jsonb_typeof(input_json)='object'),
    request_status text NOT NULL DEFAULT 'pending'
        CHECK (request_status IN ('pending','processing','completed','failed')),
    prd_id bigint REFERENCES public.products(prd_id) ON DELETE SET NULL,
    parser_version text CHECK (parser_version ~ '[^[:space:]]'),
    match_score numeric(5,2) CHECK (match_score BETWEEN 0 AND 100),
    match_decision text CHECK (match_decision IN ('pending','review','rejected','matched','new')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count>=0),
    error_code text CHECK (error_code ~ '[^[:space:]]'),
    request_warnings text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(request_warnings)),
    request_error_logs text[] NOT NULL DEFAULT '{}' CHECK (public.yp_clean_list(request_error_logs)),
    started_at timestamptz,
    completed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp()
);

CREATE INDEX request_details_client_time_idx ON public.request_details(web_client_id,created_at DESC);
CREATE INDEX request_details_product_idx ON public.request_details(prd_id) WHERE prd_id IS NOT NULL;
CREATE INDEX request_details_job_idx ON public.request_details(job_id) WHERE job_id IS NOT NULL;
CREATE INDEX request_details_pending_idx ON public.request_details(created_at,request_id)
    WHERE request_status='pending';

-- Diagnostic lookup retains every position, even after a privileged manual edit.
CREATE VIEW public.product_label_items AS
SELECT p.prd_id,x.pos AS position,x.ing_id,i.ing_standard_name,r.ins_code,
       i.is_ing_analysed,i.is_active,i.ing_id IS NULL AS missing_reference
FROM public.products p
CROSS JOIN LATERAL unnest(p.ingredients_id_list) WITH ORDINALITY x(ing_id,pos)
LEFT JOIN public.ingredients i ON i.ing_id=x.ing_id
LEFT JOIN public.ins_registry r ON r.ing_id=x.ing_id;

COMMIT;

-- Application responsibilities
-- Populate normalized_prd_name and normalized_brand at insert and on name/brand edits.
-- These are ordinary text columns. Search with the same normalization at query time.
-- Validate each ingredient ID before publishing an ordered list. Retire ingredients
-- using is_active=false to avoid missing array references after hard deletion.
-- When changing scoring inputs, clear stale scores and update updated_at atomically.
-- Save the analysis, flag and dates in one transaction. Refresh updated_at on edits.
--
-- Lookup examples (bind $1 and $2 through your SQL driver).
-- SELECT * FROM public.product_label_items WHERE prd_id=$1 ORDER BY position;
-- SELECT * FROM public.product_label_items WHERE missing_reference;
-- SELECT prd_id FROM public.products WHERE ingredients_id_list @> ARRAY[$1::bigint];
-- SELECT ing_id FROM public.ingredients WHERE public.yp_ingredient_key(ing_standard_name)=public.yp_ingredient_key($1)
-- UNION SELECT ing_id FROM public.ingredient_alias WHERE public.yp_ingredient_key(alias_name)=public.yp_ingredient_key($1);
-- SELECT prd_id,similarity(normalized_prd_name,$2) AS similarity_score
-- FROM public.products WHERE normalized_brand=$1 AND normalized_prd_name % $2
-- ORDER BY similarity_score DESC,prd_id LIMIT 30;
