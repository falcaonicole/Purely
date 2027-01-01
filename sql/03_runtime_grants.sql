-- Optional psql deployment step. Supply existing, dedicated, non-owner login
-- roles with -v api_role=... -v worker_role=... . Run as the object owner.
-- Runtime roles can link registry entries but cannot change registration data.
BEGIN;
GRANT USAGE ON SCHEMA public TO :"api_role", :"worker_role";
GRANT SELECT ON public.ingredients, public.ingredient_alias, public.ins_registry,
    public.ingredient_analysis, public.products, public.request_details
    TO :"api_role", :"worker_role";
GRANT EXECUTE ON FUNCTION public.yp_clean_list(text[]) TO :"api_role", :"worker_role";

GRANT EXECUTE ON FUNCTION public.yp_product_name(text) TO :"api_role", :"worker_role";

GRANT INSERT (token_hash), SELECT (web_client_id, token_hash, revoked_at, expires_at),
    UPDATE (last_used_at, updated_at) ON public.web_clients TO :"api_role";
-- Row locking requires UPDATE privilege on at least one column.
GRANT INSERT (ing_standard_name), UPDATE (updated_at, is_ing_analysed) ON public.ingredients TO :"api_role";
GRANT INSERT, UPDATE (updated_at) ON public.request_details TO :"api_role";
GRANT INSERT, UPDATE (prd_name, normalized_prd_name, prd_brand, normalized_brand,
    analysis_status, prd_health_score, last_analysis_date, updated_at)
    ON public.products TO :"api_role";

GRANT UPDATE (ing_standard_name, is_ing_analysed, last_analysis_date, updated_at)
    ON public.ingredients TO :"worker_role";
GRANT INSERT ON public.ingredient_alias TO :"api_role", :"worker_role";
GRANT EXECUTE ON FUNCTION public.yp_ingredient_key(text) TO :"api_role", :"worker_role";
GRANT UPDATE (ing_id, updated_on) ON public.ins_registry TO :"api_role", :"worker_role";
GRANT INSERT, UPDATE ON public.ingredient_analysis TO :"worker_role";
GRANT UPDATE (analysis_status, prd_health_score, prd_processing_category,
    last_analysis_date, updated_at) ON public.products TO :"worker_role";
GRANT UPDATE (request_status, input_json, attempt_count, error_code, request_error_logs,
    started_at, completed_at, updated_at) ON public.request_details TO :"worker_role";
COMMIT;
