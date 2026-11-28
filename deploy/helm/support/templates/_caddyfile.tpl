{{- define "support.caddyfile" -}}
{
	admin off
	http_port 8080
	https_port 8443
	servers {
		protocols h1 h2
	}
{{- if .acmeCa }}
	acme_ca {{ .acmeCa }}
{{- end }}
}

{{ .host }} {
	# `route` keeps the written order. Without it Caddy would run the `handle` blocks BEFORE
	# `respond`, and the address check below would never be reached.
	route {
		# The address of the connection itself. A forwarded-for header sent by a visitor is not used.
		@blocked not remote_ip {{ join " " .cidrs }}
		respond @blocked "Forbidden" 403

		header {
			Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
			Strict-Transport-Security "max-age=86400"
			X-Content-Type-Options nosniff
			Referrer-Policy no-referrer
			Cache-Control no-store
		}

		# Only what the chat page needs reaches the backend. Everything else is a web file or 404.
		@api path /verify /chat /approve /end /healthz
		handle @api {
			reverse_proxy fat-backend:8000 {
				# Replace, never append: the backend's rate limits trust exactly this one entry.
				header_up X-Forwarded-For {remote_host}
			}
		}
		handle {
			root * /srv
			file_server
		}
	}
}
{{- end -}}
