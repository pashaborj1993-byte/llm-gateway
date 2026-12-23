# Cloud deploy guide

> **Guide only. This project has not been deployed to AWS or Google Cloud.** The commands
> follow the providers' documentation as of December 2026 but have not been run. Check them
> against the linked pages, and expect both setups to cost money.

What the gateway needs anywhere:

- **The container**, listening on port 8080. It keeps no state, so run as many as you like.
- **Redis**, reachable on a private network, shared by all copies.
- **A teams file.** It holds only key hashes, but keep it out of a public image. Never deploy
  `teams.example.yaml`: its demo keys are public.
- **Provider keys** from a secret store, as environment variables.
- **`/readyz`** as the readiness check and **`/healthz`** as the liveness check.
- **`/metrics` and `/v1/providers` kept private.** They need no API key, so block both at the
  load balancer or expose the gateway only inside your network.
- **A load balancer idle timeout above `GATEWAY_TOTAL_TIMEOUT_S`**, or long answers get cut.

## Google Cloud Run

Based on [secrets](https://docs.cloud.google.com/run/docs/configuring/secrets) and
[connecting to Memorystore](https://docs.cloud.google.com/run/docs/integrate/redis-memorystore).

```bash
# 1. Redis on a private IP. Note its host, and the network it is attached to.
gcloud redis instances create gateway-redis --size=1 --region=$REGION
gcloud redis instances describe gateway-redis --region=$REGION \
  --format="value(host,authorizedNetwork)"

# 2. Secrets
gcloud secrets create gateway-teams --data-file=teams.yaml
gcloud secrets create openai-key --data-file=-    # paste the key, then Ctrl-D

# 3. Deploy an image you pushed to Artifact Registry
gcloud run deploy llm-gateway --image=$IMAGE --region=$REGION --port=8080 \
  --network=$NETWORK --subnet=$SUBNET \
  --set-env-vars="GATEWAY_PROVIDERS=openai,GATEWAY_TEAMS_FILE=/config/teams.yaml,GATEWAY_REDIS_URL=redis://$REDIS_HOST:6379/0" \
  --update-secrets="/config/teams.yaml=gateway-teams:latest,GATEWAY_OPENAI_API_KEY=openai-key:latest" \
  --no-allow-unauthenticated
```

The service's service account needs the *Secret Manager Secret Accessor* role on both secrets.
A comma inside a value, such as a longer provider chain, needs gcloud's
[alternative delimiter](https://docs.cloud.google.com/sdk/gcloud/reference/topic/escaping).

## AWS (ECS Express Mode)

App Runner is closed to new customers and AWS
[points to ECS Express Mode](https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html)
instead. See the
[command reference](https://docs.aws.amazon.com/cli/latest/reference/ecs/create-express-gateway-service.html).

1. Create a small ElastiCache cache (Valkey or Redis OSS) in the same VPC, and allow port 6379
   from the service's security group. If encryption in transit is on, use a `rediss://` URL.
2. ECS can't mount a secret as a file, so build a private image that contains your teams file
   and push it to ECR:

   ```dockerfile
   FROM llm-gateway
   COPY teams.yaml /config/teams.yaml
   ```

3. Store provider keys in Secrets Manager, and let the task execution role read them.
4. Create the service:

   ```bash
   aws ecs create-express-gateway-service \
     --service-name llm-gateway \
     --execution-role-arn $EXECUTION_ROLE_ARN \
     --infrastructure-role-arn $INFRASTRUCTURE_ROLE_ARN \
     --health-check-path /readyz \
     --scaling-target '{"minTaskCount":2,"maxTaskCount":4}' \
     --primary-container '{
       "image": "'$IMAGE'",
       "containerPort": 8080,
       "environment": [
         {"name": "GATEWAY_PROVIDERS", "value": "openai,anthropic"},
         {"name": "GATEWAY_TEAMS_FILE", "value": "/config/teams.yaml"},
         {"name": "GATEWAY_REDIS_URL", "value": "'$REDIS_URL'"}
       ],
       "secrets": [
         {"name": "GATEWAY_OPENAI_API_KEY", "valueFrom": "'$OPENAI_SECRET_ARN'"},
         {"name": "GATEWAY_ANTHROPIC_API_KEY", "valueFrom": "'$ANTHROPIC_SECRET_ARN'"}
       ]
     }'
   ```

## Before real traffic

- Set `GATEWAY_RATE_LIMIT_FAIL_OPEN=false` if overspending is worse for you than an outage.
- Put your providers' current prices in the teams file. The example prices are only examples.
- Run [`loadtest/run.py`](../loadtest/run.py) on the machine type you chose. The README's
  numbers are from a different one.
