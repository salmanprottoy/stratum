import tempfile
import unittest
from pathlib import Path

import check_aks_render
import check_terraform_policy

REPO = Path(__file__).resolve().parents[2]

BASE_VALUES = """\
database:
  url: ""

embedding:
  provider: openai
  apiKey: ""

llm:
  provider: openai
  apiKey: ""

seed:
  enabled: true
  tenantSlug: demo
  apiKey: ""

ingress:
  enabled: true
  hostname: "api.stratum.example.com"
  alb:
    id: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.ServiceNetworking/trafficControllers/alb-stratumdev"
    frontendName: "frontend-stratumdev"
  tls:
    acmeEmail: "ops@stratum.example.com"
    acmeServer: "https://acme-v02.api.letsencrypt.org/directory"
  waf:
    policyId: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.Network/applicationGatewayWebApplicationFirewallPolicies/waf-stratumdev"

networkPolicy:
  apiIngressCidrs:
    - "10.20.16.0/24"
"""

BASE_RENDER = """\
apiVersion: v1
kind: ServiceAccount
metadata:
  name: stratum-stratum-api
  annotations:
    azure.workload.identity/client-id: "api-id"
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: stratum-stratum-worker
  annotations:
    azure.workload.identity/client-id: "worker-id"
---
apiVersion: v1
kind: Secret
metadata:
  name: stratum-stratum-env
stringData:
  DATABASE_URL: "postgres://user:pass@db:5432/stratum"
  STORAGE_CONNECTION_STRING: ""
  EMBEDDING_API_KEY: ""
  LLM_API_KEY: ""
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-api
spec:
  replicas: 2
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: api
          securityContext:
            runAsUser: 65532
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-relay
spec:
  replicas: 1
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: relay
          securityContext:
            runAsUser: 65532
        - name: sweeper
          securityContext:
            runAsUser: 10001
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-worker
spec:
  replicas: 0
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: worker
          securityContext:
            runAsUser: 10001
---
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: stratum-stratum-worker
spec:
  minReplicaCount: 0
  triggers:
    - type: azure-servicebus
      metadata:
        namespace: "stratum-sb"
        queueName: "documents"
---
apiVersion: keda.sh/v1alpha1
kind: TriggerAuthentication
metadata:
  name: stratum-stratum-keda-auth
spec:
  podIdentity:
    provider: azure-workload
    identityId: keda-id
---
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-migrate
spec:
  template:
    spec:
      containers:
        - name: migrate
          env:
            - name: DATABASE_URL
              value: "postgres://user:pass@db:5432/stratum"
          securityContext:
            runAsUser: 65532
---
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-seed
spec:
  template:
    spec:
      containers:
        - name: seed
          command: ["/seed", "-slug", "demo", "-key", ""]
          securityContext:
            runAsUser: 65532
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: stratum-stratum-api
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: stratum
      app.kubernetes.io/instance: stratum
      app.kubernetes.io/component: api
  policyTypes: ["Ingress", "Egress"]
  ingress:
    - from:
        - ipBlock:
            cidr: "10.20.16.0/24"
      ports:
        - protocol: TCP
          port: 8080
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: observability
      ports:
        - protocol: TCP
          port: 9090
  egress:
    - ports:
        - protocol: TCP
          port: 443
---
apiVersion: cert-manager.io/v1
kind: Issuer
metadata:
  name: stratum-stratum-api-letsencrypt
spec:
  acme:
    server: "https://acme-v02.api.letsencrypt.org/directory"
    email: "ops@stratum.example.com"
    privateKeySecretRef:
      name: stratum-stratum-api-letsencrypt-account-key
    solvers:
      - http01:
          gatewayHTTPRoute:
            parentRefs:
              - name: stratum-stratum-api
                namespace: stratum
                kind: Gateway
                sectionName: http
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: stratum-stratum-api-tls
spec:
  secretName: stratum-stratum-api-tls
  issuerRef:
    kind: Issuer
    name: stratum-stratum-api-letsencrypt
  dnsNames:
    - "api.stratum.example.com"
---
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: stratum-stratum-api
  labels:
    app.kubernetes.io/name: stratum
  annotations:
    alb.networking.azure.io/alb-id: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.ServiceNetworking/trafficControllers/alb-stratumdev"
spec:
  gatewayClassName: "azure-alb-external"
  addresses:
    - type: alb.networking.azure.io/alb-frontend
      value: "frontend-stratumdev"
  listeners:
    - name: http
      protocol: HTTP
      port: 80
      hostname: "api.stratum.example.com"
      allowedRoutes:
        namespaces:
          from: Same
    - name: https
      protocol: HTTPS
      port: 443
      hostname: "api.stratum.example.com"
      tls:
        mode: Terminate
        certificateRefs:
          - kind: Secret
            name: stratum-stratum-api-tls
      allowedRoutes:
        namespaces:
          from: Same
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: stratum-stratum-api-https
spec:
  parentRefs:
    - name: stratum-stratum-api
      sectionName: https
  hostnames:
    - "api.stratum.example.com"
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /v1
        - path:
            type: Exact
            value: /healthz
      backendRefs:
        - name: stratum-stratum-api
          port: 8080
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: stratum-stratum-api-http-redirect
spec:
  parentRefs:
    - name: stratum-stratum-api
      sectionName: http
  hostnames:
    - "api.stratum.example.com"
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      filters:
        - type: RequestRedirect
          requestRedirect:
            scheme: https
            statusCode: 301
            port: 443
---
apiVersion: alb.networking.azure.io/v1
kind: WebApplicationFirewallPolicy
metadata:
  name: stratum-stratum-api-waf
spec:
  targetRef:
    group: gateway.networking.k8s.io
    kind: Gateway
    name: stratum-stratum-api
    namespace: stratum
  webApplicationFirewall:
    id: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.Network/applicationGatewayWebApplicationFirewallPolicies/waf-stratumdev"
"""


class AksRenderCheckTest(unittest.TestCase):
    def test_current_render_and_values_pass(self):
        self.assertEqual(
            [], check_aks_render.check_aks_render(BASE_RENDER, BASE_VALUES)
        )

    def test_ingress_is_rejected(self):
        render = BASE_RENDER + """\
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: stratum-stratum-api
"""
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("Ingress" in error for error in errors), errors)

    def test_missing_seed_job_is_rejected(self):
        render = BASE_RENDER.replace(
            """\
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-seed
""",
            """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: stratum-stratum-seed
""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("seed Job" in error for error in errors), errors)

    def test_migrate_database_url_must_come_from_values(self):
        render = BASE_RENDER.replace(
            """\
            - name: DATABASE_URL
              value: "postgres://user:pass@db:5432/stratum"
          securityContext:
            runAsUser: 65532""",
            """\
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: stratum-stratum-env
                  key: DATABASE_URL
          securityContext:
            runAsUser: 65532""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("migrate" in error and "DATABASE_URL" in error for error in errors),
            errors,
        )

    def test_worker_numeric_uid_is_enforced(self):
        render = BASE_RENDER.replace(
            """\
        - name: worker
          securityContext:
            runAsUser: 10001""",
            """\
        - name: worker
          securityContext:
            runAsUser: 65532""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("worker" in error and "runAsUser" in error for error in errors),
            errors,
        )

    def test_worker_replicas_must_start_at_zero(self):
        render = BASE_RENDER.replace(
            """\
  name: stratum-stratum-worker
spec:
  replicas: 0""",
            """\
  name: stratum-stratum-worker
spec:
  replicas: 1""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("replicas" in error for error in errors), errors)

    def test_scaledobject_min_replicas_must_be_zero(self):
        render = BASE_RENDER.replace("minReplicaCount: 0", "minReplicaCount: 1")
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("minReplicaCount" in error for error in errors), errors)

    def test_scaledobject_namespace_must_be_short_name(self):
        render = BASE_RENDER.replace(
            '        namespace: "stratum-sb"',
            '        namespace: "stratum-sb.servicebus.windows.net"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("short name" in error for error in errors), errors)

    def test_servicebus_connection_string_is_rejected(self):
        render = BASE_RENDER.replace(
            '  LLM_API_KEY: ""',
            '  LLM_API_KEY: ""\n  SERVICEBUS_CONNECTION_STRING: "Endpoint=example"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("SERVICEBUS_CONNECTION_STRING" in error for error in errors), errors
        )

    def test_committed_provider_keys_must_stay_empty(self):
        render = BASE_RENDER.replace(
            '  EMBEDDING_API_KEY: ""', '  EMBEDDING_API_KEY: "sk-real"'
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("EMBEDDING_API_KEY" in error for error in errors), errors
        )

    def test_seed_key_must_stay_empty(self):
        render = BASE_RENDER.replace(
            'command: ["/seed", "-slug", "demo", "-key", ""]',
            'command: ["/seed", "-slug", "demo", "-key", "dev-key-stratum"]',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("seed" in error for error in errors), errors)

    def test_values_need_seed_block_and_key_placeholders(self):
        values = BASE_VALUES.replace(
            """\
seed:
  enabled: true
  tenantSlug: demo
  apiKey: ""
""",
            "",
        )
        errors = check_aks_render.check_aks_values(values)
        self.assertTrue(any("seed block" in error for error in errors), errors)

        values = BASE_VALUES.replace(
            'embedding:\n  provider: openai\n  apiKey: ""',
            "embedding:\n  provider: openai",
        )
        errors = check_aks_render.check_aks_values(values)
        self.assertTrue(
            any("embedding.apiKey" in error for error in errors), errors
        )

    def test_workload_identity_label_is_required(self):
        render = BASE_RENDER.replace(
            '      labels:\n        azure.workload.identity/use: "true"',
            "      labels:\n        app: stratum",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("workload identity" in error.lower() for error in errors), errors
        )

    def test_missing_waf_policy_is_rejected(self):
        render = BASE_RENDER.replace(
            "kind: WebApplicationFirewallPolicy", "kind: ConfigMap", 1
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("WebApplicationFirewallPolicy" in error for error in errors), errors
        )

    def test_waf_policy_must_bind_the_waf_id(self):
        render = BASE_RENDER.replace(
            "    id: \"/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.Network/applicationGatewayWebApplicationFirewallPolicies/waf-stratumdev\"",
            '    id: "/subscriptions/11111111-1111-1111-1111-111111111111/other"',
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("WAF" in error for error in errors), errors)

    def test_waf_policy_must_target_the_gateway(self):
        render = BASE_RENDER.replace(
            """\
  targetRef:
    group: gateway.networking.k8s.io
    kind: Gateway
    name: stratum-stratum-api""",
            """\
  targetRef:
    group: gateway.networking.k8s.io
    kind: Gateway
    name: other-gateway""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("WAF" in error and "target" in error for error in errors), errors)

    def test_gateway_requires_https_listener(self):
        render = BASE_RENDER.replace(
            """\
    - name: https
      protocol: HTTPS""",
            """\
    - name: https
      protocol: HTTP""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("HTTPS" in error for error in errors), errors)

    def test_gateway_requires_alb_annotation(self):
        render = BASE_RENDER.replace(
            '    alb.networking.azure.io/alb-id: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.ServiceNetworking/trafficControllers/alb-stratumdev"\n',
            "",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("ALB annotation" in error for error in errors), errors)

    def test_certificate_secret_matches_gateway(self):
        render = BASE_RENDER.replace(
            "  secretName: stratum-stratum-api-tls",
            "  secretName: stratum-stratum-api-other",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("TLS secret" in error for error in errors), errors)

    def test_https_redirect_is_required(self):
        render = BASE_RENDER.replace(
            "        - type: RequestRedirect",
            "        - type: ExtensionRef",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("redirect" in error.lower() for error in errors), errors)

    def test_redirect_must_use_https_301(self):
        render = BASE_RENDER.replace(
            "            scheme: https\n            statusCode: 301",
            "            scheme: http\n            statusCode: 302",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("redirect" in error.lower() for error in errors), errors)

    def test_https_route_backend_port_is_checked(self):
        render = BASE_RENDER.replace(
            """\
      backendRefs:
        - name: stratum-stratum-api
          port: 8080""",
            """\
      backendRefs:
        - name: stratum-stratum-api
          port: 8081""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("backend" in error for error in errors), errors)

    def test_https_route_must_not_expose_root_path(self):
        render = BASE_RENDER.replace(
            """\
    - matches:
        - path:
            type: PathPrefix
            value: /v1
        - path:
            type: Exact
            value: /healthz""",
            """\
    - matches:
        - path:
            type: PathPrefix
            value: /""",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("HTTPS route" in error and "/v1" in error for error in errors),
            errors,
        )

    def test_https_route_rejects_readiness_path(self):
        render = BASE_RENDER.replace(
            "            value: /healthz\n",
            "            value: /readyz\n",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("HTTPS route" in error and "/healthz" in error for error in errors),
            errors,
        )

    def test_https_route_rejects_extra_rule(self):
        render = BASE_RENDER.replace(
            """\
      backendRefs:
        - name: stratum-stratum-api
          port: 8080""",
            """\
      backendRefs:
        - name: stratum-stratum-api
          port: 8080
    - matches:
        - path:
            type: PathPrefix
            value: /""",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("HTTPS route" in error and "one rule" in error for error in errors),
            errors,
        )

    def test_issuer_solver_uses_gateway_http_route(self):
        render = BASE_RENDER.replace(
            """\
              - name: stratum-stratum-api
                namespace: stratum
                kind: Gateway
                sectionName: http""",
            """\
              - name: stratum-stratum-api
                namespace: stratum
                kind: Gateway
                sectionName: https""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("solver" in error for error in errors), errors)

    def test_api_network_policy_requires_ip_block(self):
        render = BASE_RENDER.replace(
            """\
    - from:
        - ipBlock:
            cidr: "10.20.16.0/24"
      ports:
        - protocol: TCP
          port: 8080""",
            """\
    - ports:
        - protocol: TCP
          port: 8080""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "8080" in error for error in errors),
            errors,
        )

    def test_api_network_policy_rejects_extra_any_source_rule(self):
        render = BASE_RENDER.replace(
            "          port: 9090\n  egress:",
            "          port: 9090\n    - ports:\n        - protocol: TCP\n          port: 8080\n  egress:",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "8080" in error for error in errors),
            errors,
        )

    def test_api_network_policy_cidr_matches_values(self):
        render = BASE_RENDER.replace(
            '            cidr: "10.20.16.0/24"',
            '            cidr: "10.20.99.0/24"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "configured" in error for error in errors),
            errors,
        )

    def test_api_network_policy_rejects_world_cidr(self):
        render = BASE_RENDER.replace(
            '            cidr: "10.20.16.0/24"',
            '            cidr: "0.0.0.0/0"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "0.0.0.0/0" in error for error in errors),
            errors,
        )

    def test_api_network_policy_checks_rules_that_omit_ports(self):
        render = BASE_RENDER.replace(
            "          port: 9090\n  egress:",
            "          port: 9090\n    - from:\n        - namespaceSelector: {}\n  egress:",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "8080" in error for error in errors),
            errors,
        )

    def test_api_network_policy_checks_rules_with_empty_ports(self):
        render = BASE_RENDER.replace(
            "          port: 9090\n  egress:",
            "          port: 9090\n    - ports: []\n  egress:",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "8080" in error for error in errors),
            errors,
        )

    def test_api_network_policy_checks_port_ranges_that_include_8080(self):
        render = BASE_RENDER.replace(
            "          port: 9090\n  egress:",
            "          port: 9090\n"
            "    - from:\n"
            "        - namespaceSelector: {}\n"
            "      ports:\n"
            "        - protocol: TCP\n"
            "          port: 8000\n"
            "          endPort: 8100\n"
            "  egress:",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "8080" in error for error in errors),
            errors,
        )

    def test_api_network_policy_accepts_port_range_with_configured_cidr(self):
        render = BASE_RENDER.replace(
            "          port: 8080",
            "          port: 8000\n          endPort: 8100",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertEqual(
            [], [error for error in errors if "API NetworkPolicy" in error], errors
        )

    def test_api_network_policy_rejects_selector_peer_with_valid_cidr(self):
        render = BASE_RENDER.replace(
            """\
    - from:
        - ipBlock:
            cidr: "10.20.16.0/24"
      ports:
        - protocol: TCP
          port: 8080""",
            """\
    - from:
        - ipBlock:
            cidr: "10.20.16.0/24"
        - namespaceSelector: {}
      ports:
        - protocol: TCP
          port: 8080""",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("API NetworkPolicy" in error and "selector" in error for error in errors),
            errors,
        )

    def test_api_network_policy_reports_invalid_peer_once(self) -> None:
        old = (
            "        - ipBlock:\n"
            "            cidr: \"10.20.16.0/24\"\n"
        )
        render = BASE_RENDER.replace(
            old,
            "        - podSelector: {}\n",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertEqual(
            [
                "API NetworkPolicy: ingress on port 8080 must use only "
                "configured ipBlock CIDRs, not selector peers"
            ],
            [error for error in errors if "API NetworkPolicy" in error],
            errors,
        )

    def test_aks_values_require_ingress_configuration(self):
        mutations = (
            ("  enabled: true\n  hostname:", "  enabled: false\n  hostname:", "ingress.enabled"),
            (
                '  hostname: "api.stratum.example.com"',
                '  hostname: ""',
                "ingress.hostname",
            ),
            (
                '    frontendName: "frontend-stratumdev"',
                '    frontendName: ""',
                "ingress.alb.frontendName",
            ),
            (
                '    acmeEmail: "ops@stratum.example.com"',
                '    acmeEmail: ""',
                "ingress.tls.acmeEmail",
            ),
            (
                '    acmeServer: "https://acme-v02.api.letsencrypt.org/directory"',
                '    acmeServer: "http://acme-staging.example.com/directory"',
                "ingress.tls.acmeServer",
            ),
            (
                '    policyId: "/subscriptions/11111111-1111-1111-1111-111111111111/resourceGroups/rg-stratumdev/providers/Microsoft.Network/applicationGatewayWebApplicationFirewallPolicies/waf-stratumdev"',
                '    policyId: ""',
                "ingress.waf.policyId",
            ),
            (
                '  apiIngressCidrs:\n    - "10.20.16.0/24"',
                "  apiIngressCidrs: []",
                "apiIngressCidrs",
            ),
            (
                '    - "10.20.16.0/24"',
                '    - "0.0.0.0/0"',
                "0.0.0.0/0",
            ),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected):
                values = BASE_VALUES.replace(old, new, 1)
                self.assertNotEqual(BASE_VALUES, values, old)
                errors = check_aks_render.check_aks_values(values)
                self.assertTrue(
                    any(expected in error for error in errors), (expected, errors)
                )

    def test_render_must_match_aks_values(self):
        values = BASE_VALUES.replace(
            "waf-stratumdev", "waf-other", 1
        )
        errors = check_aks_render.check_aks_render(BASE_RENDER, values)
        self.assertTrue(any("WAF" in error for error in errors), errors)


class TerraformPolicyTest(unittest.TestCase):
    def test_current_terraform_config_passes(self):
        self.assertEqual(
            [], check_terraform_policy.scan_directory(REPO / "infra/terraform/azure")
        )

    def test_forbidden_authorization_rule_fails(self):
        errors = check_terraform_policy.scan_text(
            'resource "azurerm_servicebus_queue_authorization_rule" "documents" {}\n'
        )
        self.assertTrue(errors)
        self.assertIn("authorization_rule", errors[0])

    def test_forbidden_sas_resource_fails(self):
        for line in (
            'resource "azurerm_storage_account_sas" "documents" {}',
            'data "azurerm_storage_account_sas" "documents" {}',
        ):
            errors = check_terraform_policy.scan_text(line)
            self.assertTrue(errors, line)
            self.assertIn("_sas", errors[0])

    def test_forbidden_storage_account_key_fails(self):
        errors = check_terraform_policy.scan_text(
            'resource "azurerm_storage_account_key" "documents" {}\n'
        )
        self.assertTrue(errors)
        self.assertIn("storage_account_key", errors[0])

    def test_comments_and_benign_resources_pass(self):
        text = """\
# resource "azurerm_servicebus_namespace_authorization_rule" "old" {}
resource "azurerm_servicebus_namespace" "main" {}
resource "azurerm_servicebus_queue" "documents" {}
resource "azurerm_storage_account" "main" {}
"""
        self.assertEqual([], check_terraform_policy.scan_text(text))

    def test_directory_scan_reports_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.tf"
            path.write_text(
                'resource "azurerm_servicebus_namespace_authorization_rule" "x" {}\n'
            )
            errors = check_terraform_policy.scan_directory(tmp)
            self.assertEqual(1, len(errors), errors)
            self.assertIn("bad.tf", errors[0])


if __name__ == "__main__":
    unittest.main()
