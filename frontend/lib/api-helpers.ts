import { createClient } from "@/lib/server"
import { cookies } from "next/headers"
import { cached, invalidateCache } from "./redis"
import { createClient as createSupabaseClient } from '@supabase/supabase-js'

function getAdminClient() {
  return createSupabaseClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_ROLE_KEY!,
    { auth: { autoRefreshToken: false, persistSession: false } }
  )
}

export async function authenticateRequest(): Promise<
  | { authenticated: true; user: any; profile: any; error: null; supabase: any }
  | { authenticated: false; user: null; profile: null; error: string; supabase: any }
> {
  let user: any = null
  let authError: any = null
  let supabase: any = null

  // 1. Try Bearer token from authorization header first (instant, avoids cookie sync race)
  try {
    const { headers: nextHeaders } = await import('next/headers')
    const headerList = await nextHeaders()
    const authHeader = headerList.get('authorization')
    const bearerToken = authHeader?.startsWith('Bearer ') ? authHeader.substring(7).trim() : null
    if (bearerToken) {
      const admin = getAdminClient()
      const { data: tokenData, error: tokenErr } = await admin.auth.getUser(bearerToken)
      if (!tokenErr && tokenData?.user) {
        user = tokenData.user
        supabase = admin
      }
    }
  } catch {}

  // 2. Fall back to cookie-based session
  if (!user) {
    try {
      const { cookies: nextCookies } = await import('next/headers')
      const cookieStore = await nextCookies()
      const allCookies = cookieStore.getAll()
      const hasAuthCookie = allCookies.some(c => c.name.includes('auth-token') || c.name.startsWith('sb-'))
      if (!hasAuthCookie) {
        return { authenticated: false, user: null, profile: null, error: "Authentication required", supabase: null }
      }

      supabase = await createClient()
      const authPromise = supabase.auth.getUser()
      const timeoutPromise = new Promise<{ data: { user: null }; error: Error }>((_, reject) =>
        setTimeout(() => reject(new Error('Auth request timeout')), 4000)
      )
      const result = await Promise.race([authPromise, timeoutPromise])
      user = result?.data?.user ?? null
      authError = result?.error ?? null
    } catch (err: any) {
      authError = err
    }
  }

  if (authError || !user) {
    return { authenticated: false, user: null, profile: null, error: "Authentication required", supabase }
  }

  // Profile lookup with Redis caching & resilient admin fallback
  let profile: any = null
  try {
    const profilePromise = cached(
      `auth-profile:${user.id}`,
      async () => {
        const admin = getAdminClient()
        const { data, error: pErr } = await admin
          .from('profiles')
          .select('*')
          .eq('id', user.id)
          .maybeSingle()
        if (pErr) {
          console.warn('[api-helpers] Admin profile lookup notice:', pErr.message)
        }
        return data
      },
      120
    )
    const profileTimeout = new Promise<any>((resolve) =>
      setTimeout(() => resolve(null), 3000)
    )
    profile = await Promise.race([profilePromise, profileTimeout])
  } catch (cacheErr) {
    console.warn('[api-helpers] Profile cache lookup notice:', cacheErr)
  }

  // If DB lookup timed out or failed, query directly with admin once
  if (!profile) {
    try {
      const admin = getAdminClient()
      const { data } = await admin.from('profiles').select('*').eq('id', user.id).maybeSingle()
      if (data) {
        profile = data
      }
    } catch {}
  }

  // Fallback profile if record is still missing in database
  if (!profile) {
    profile = {
      id: user.id,
      email: user.email,
      full_name: user.user_metadata?.full_name || user.user_metadata?.name || 'Partner',
      role: user.app_metadata?.role || user.user_metadata?.role || 'client',
      organization_id: user.id,
      plan_tier: 'starter',
      paid_minutes_limit: 100,
      paid_minutes_used: 0,
      demo_minutes_limit: 15,
      demo_minutes_used: 0,
    }
  }

  // Auto-heal missing organization_id using admin client (always provision isolated org, never assign another tenant's org)
  if (!profile.organization_id) {
    try {
      const supabaseAdmin = getAdminClient()
      const orgName = `${profile.full_name || 'User'}'s Workspace`
      const { data: newOrg } = await supabaseAdmin
        .from('organizations')
        .insert({ name: orgName })
        .select('id')
        .single()
      const orgId = newOrg?.id

      if (orgId) {
        const { error: updateErr } = await supabaseAdmin
          .from('profiles')
          .update({ organization_id: orgId })
          .eq('id', user.id)
        
        if (!updateErr) {
          profile.organization_id = orgId
          await invalidateCache(`auth-profile:${user.id}`)
        }
      }
    } catch (err) {
      console.error('[API Helpers] Failed to auto-assign organization:', err)
      profile.organization_id = user.id
    }
  }

  if (!supabase) {
    supabase = getAdminClient()
  }

  return { authenticated: true, user, profile, error: null, supabase }
}
