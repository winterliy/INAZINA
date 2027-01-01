# Loaded only by the Supabase-backed Mac launcher.
export INAZINA_FUNNEL_HOST=node.tail0357c7.ts.net
export INAZINA_COOKIE_SECURE=true
export INAZINA_OIDC_ISSUER="https://$INAZINA_FUNNEL_HOST/oidc"
export INAZINA_OIDC_CLIENTS='[{"clientId":"naru","redirectUris":["https://node.tail0357c7.ts.net:8443/api/auth/oidc/callback"],"postLogoutRedirectUris":["https://winterliy.github.io/INAZINA/naru/"]},{"clientId":"console","maxAgeSeconds":900,"redirectUris":["https://node.tail0357c7.ts.net:10000/api/auth/oidc/callback"],"postLogoutRedirectUris":["https://winterliy.github.io/INAZINA/console/"]}]'
if [[ "${INAZINA_WORK:-off}" == on ]]; then
  export WORK_PAGES_ORIGIN="https://winterliy.github.io"
fi
export WORK_API_PORT=4317
