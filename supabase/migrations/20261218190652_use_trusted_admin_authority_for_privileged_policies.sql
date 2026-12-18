-- Applied to production as Supabase migration 20261218190652.
-- Use admin_users as the trusted source of admin authority. User-editable
-- user_metadata, user_profiles.role and users.account_type must not grant admin.

CREATE OR REPLACE FUNCTION public.is_trusted_admin()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO 'public'
AS $function$
  SELECT EXISTS (
    SELECT 1
    FROM public.admin_users au
    WHERE au.user_id = auth.uid()
      AND lower(coalesce(au.role, '')) IN ('admin', 'super_admin')
  );
$function$;

CREATE OR REPLACE FUNCTION public.is_dashboard_admin()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO 'public'
AS $function$
  SELECT public.is_trusted_admin();
$function$;

CREATE OR REPLACE FUNCTION public.is_admin_user()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO 'public'
AS $function$
  SELECT public.is_trusted_admin();
$function$;

CREATE OR REPLACE FUNCTION public.guard_user_privilege_fields()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'public'
AS $function$
BEGIN
  IF coalesce(auth.role(), '') = 'service_role' OR public.is_trusted_admin() THEN
    RETURN NEW;
  END IF;

  IF TG_TABLE_NAME = 'users'
     AND NEW.account_type IS DISTINCT FROM OLD.account_type THEN
    RAISE EXCEPTION 'Only a trusted administrator may change account type';
  END IF;

  IF TG_TABLE_NAME = 'user_profiles'
     AND (
       NEW.role IS DISTINCT FROM OLD.role
       OR NEW.role_id IS DISTINCT FROM OLD.role_id
     ) THEN
    RAISE EXCEPTION 'Only a trusted administrator may change profile role';
  END IF;

  RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS guard_users_account_type ON public.users;
CREATE TRIGGER guard_users_account_type
BEFORE UPDATE OF account_type ON public.users
FOR EACH ROW EXECUTE FUNCTION public.guard_user_privilege_fields();

DROP TRIGGER IF EXISTS guard_user_profiles_roles ON public.user_profiles;
CREATE TRIGGER guard_user_profiles_roles
BEFORE UPDATE OF role, role_id ON public.user_profiles
FOR EACH ROW EXECUTE FUNCTION public.guard_user_privilege_fields();

DROP POLICY IF EXISTS "Admins can insert admin logs" ON public.admin_logs;
DROP POLICY IF EXISTS "Admin insert logs" ON public.admin_logs;
DROP POLICY IF EXISTS "Admins can view admin logs" ON public.admin_logs;

CREATE POLICY "Trusted admins can insert admin logs"
  ON public.admin_logs FOR INSERT TO authenticated
  WITH CHECK (public.is_trusted_admin());

CREATE POLICY "Trusted admins can view admin logs"
  ON public.admin_logs FOR SELECT TO authenticated
  USING (public.is_trusted_admin());

DROP POLICY IF EXISTS "Admins can delete services" ON public.services;
DROP POLICY IF EXISTS "Admins can insert services" ON public.services;
DROP POLICY IF EXISTS "Admins can update services" ON public.services;
DROP POLICY IF EXISTS "Admins can view services" ON public.services;
DROP POLICY IF EXISTS "Admins can write services" ON public.services;

CREATE POLICY "Trusted admins can delete services"
  ON public.services FOR DELETE TO authenticated
  USING (public.is_trusted_admin());

CREATE POLICY "Trusted admins can insert services"
  ON public.services FOR INSERT TO authenticated
  WITH CHECK (public.is_trusted_admin());

CREATE POLICY "Trusted admins can update services"
  ON public.services FOR UPDATE TO authenticated
  USING (public.is_trusted_admin())
  WITH CHECK (public.is_trusted_admin());

CREATE POLICY "Trusted admins can view services"
  ON public.services FOR SELECT TO authenticated
  USING (public.is_trusted_admin());

DROP POLICY IF EXISTS "Dashboard admins manage service prices" ON public.service_prices;
CREATE POLICY "Dashboard admins manage service prices"
  ON public.service_prices
  FOR ALL TO authenticated
  USING (public.is_trusted_admin())
  WITH CHECK (public.is_trusted_admin());

GRANT EXECUTE ON FUNCTION public.is_trusted_admin() TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_dashboard_admin() TO authenticated;
GRANT EXECUTE ON FUNCTION public.is_admin_user() TO authenticated;
