#!/usr/bin/env bash
# Despliegue y uso de cdcol-fm en AWS (ADR 0005). Necesita AWS CLI v2 con credenciales
# (`aws configure`) y Docker. En Windows corre en Git Bash.
#
#   infra/aws/cdcol-aws.sh pila tu@correo.com    # crea o actualiza bucket, Batch y presupuesto
#   infra/aws/cdcol-aws.sh llaves                # sube las llaves de CDSE de .env a SSM
#   infra/aws/cdcol-aws.sh imagen                # construye y sube la imagen Docker a ECR
#   infra/aws/cdcol-aws.sh probar                # 1 bloque × 1 mes, para medir disco y costo
#   infra/aws/cdcol-aws.sh lanzar ZONA MES [BLOQUES] [con|sin]   # sin = solo óptico
#   infra/aws/cdcol-aws.sh avance ZONA           # bloques listos por mes y producto (en S3)
#   infra/aws/cdcol-aws.sh inventario [ZONA]     # mete el inventario en docs/avances/borrador.html
#   infra/aws/cdcol-aws.sh lanzar-optico ZONA MES [POR_TRABAJO]  # solo S2, en varios trabajos
#   infra/aws/cdcol-aws.sh estado                # últimos trabajos
#   infra/aws/cdcol-aws.sh medicion ZONA MES     # tiempo, memoria y disco de esa corrida
#   infra/aws/cdcol-aws.sh registros             # registros de los trabajos, en vivo
# Página del chat (ADR 0006), en la pila cdcol-fm-web:
#   infra/aws/cdcol-aws.sh web-llave             # sube ANTHROPIC_API_KEY de .env a SSM
#   infra/aws/cdcol-aws.sh web                   # despliega o actualiza todo (pila, imagen, página)
#   infra/aws/cdcol-aws.sh web-publicar          # solo vuelve a subir web/
#   infra/aws/cdcol-aws.sh usuario CORREO        # da acceso (le llega una contraseña temporal)
#   infra/aws/cdcol-aws.sh web-registros         # registros de la API, en vivo
#   infra/aws/cdcol-aws.sh dominio DOMINIO       # dominio propio (Route 53 + certificado + CloudFront)
set -euo pipefail

export AWS_REGION="${AWS_REGION:-us-west-2}"  # donde están los COG de S2 de Earth Search
# sin paginador: la tabla de `pila` se quedaba en "-- Más --" esperando una tecla
export AWS_PAGER=""
# Git Bash convierte los argumentos que empiezan con / en rutas de Windows; los nombres de SSM y
# de los grupos de registros empiezan con /cdcol-fm o /aws/lambda y deben llegar tal cual
export MSYS2_ARG_CONV_EXCL="/cdcol-fm;/aws/lambda${MSYS2_ARG_CONV_EXCL:+;$MSYS2_ARG_CONV_EXCL}"
PILA=cdcol-fm
PILA_WEB=cdcol-fm-web
RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"

salida() {  # valor de una salida de la pila (la principal o la que se indique)
  aws cloudformation describe-stacks --stack-name "${2:-$PILA}" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

# Lo que copia cada imagen (ver su Dockerfile). Solo un cambio sin commit ahí la marca
DENTRO_CALCULO=(src config experimentos README.md Dockerfile pyproject.toml uv.lock)
DENTRO_WEB=(src config web infra/aws/web.Dockerfile README.md pyproject.toml uv.lock)

commit_actual() {  # commit_actual RUTAS...
  # el commit queda en el linaje de cada ítem (la imagen no trae .git); con cambios sin
  # commit en lo que copia la imagen se marca, porque su código ya no es exactamente ese commit
  local c
  c=$(git -C "$RAIZ" rev-parse HEAD)
  { git -C "$RAIZ" diff --quiet HEAD -- "$@" \
      && [ -z "$(git -C "$RAIZ" ls-files --others --exclude-standard -- "$@")" ]; } \
    || c="$c-modificado"
  echo "$c"
}

desplegar_web() {  # $1 = URI@digest de la imagen, o vacío si aún no hay
  aws cloudformation deploy --stack-name "$PILA_WEB" \
    --template-file "$RAIZ/infra/aws/web.yaml" \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --parameter-overrides BucketDatos="$(salida Bucket)" ImagenWeb="$1" \
      ColaBatch="$(salida Cola)" CuotaDiaria="${CUOTA_DIARIA:-40}"
}

publicar_web() {
  local bucket api config
  bucket=$(salida BucketWeb "$PILA_WEB")
  api=$(salida Api "$PILA_WEB")
  config=$(mktemp)
  cat > "$config" <<EOF
// Generado por cdcol-aws.sh web-publicar: no editar a mano.
window.CDCOL = {
  api: "${api%/}",
  cognito: { dominio: "$(salida CognitoDominio "$PILA_WEB")", cliente: "$(salida Cliente "$PILA_WEB")" },
  publico: true,  // mirar y preguntar sin sesión; pedir cálculos la exige
};
EOF
  # <ruta>/ = los avances (web/avances.html); <ruta>/cubo/ = el mapa y el chat (el resto de web/)
  local ruta
  ruta=$(salida Ruta "$PILA_WEB" 2>/dev/null || true)
  [ -z "$ruta" ] || [ "$ruta" = None ] && ruta="educacion/doctorado/cdcol-fm"
  aws s3 sync "$RAIZ/web" "s3://$bucket/$ruta/cubo" --delete \
    --exclude config.js --exclude avances.html
  aws s3 cp "$RAIZ/web/avances.html" "s3://$bucket/$ruta/index.html" \
    --content-type "text/html; charset=utf-8"
  aws s3 cp "$config" "s3://$bucket/$ruta/cubo/config.js" --cache-control no-cache \
    --content-type application/javascript
  rm -f "$config"
  # lo que quedó fuera de la ruta (la página vieja en la raíz) ya no se sirve: se borra
  aws s3 rm "s3://$bucket" --recursive --exclude "$ruta/*" >/dev/null
  # "/*" no es una ruta de Windows: que Git Bash no la convierta
  MSYS2_ARG_CONV_EXCL="*" aws cloudfront create-invalidation \
    --distribution-id "$(salida Distribucion "$PILA_WEB")" --paths "/*" >/dev/null
  echo "Página: $(salida Pagina "$PILA_WEB")  (CloudFront tarda unos minutos en refrescar)"
}

case "${1:-}" in
  pila)
    correo="${2:?uso: pila CORREO [PRESUPUESTO_USD]}"
    vpc=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true \
      --query 'Vpcs[0].VpcId' --output text)
    [ "$vpc" = "None" ] && { echo "No hay VPC por defecto en $AWS_REGION" >&2; exit 1; }
    subredes=$(aws ec2 describe-subnets \
      --filters Name=vpc-id,Values="$vpc" Name=default-for-az,Values=true \
      --query 'Subnets[].SubnetId' --output text | tr '\t' ',')
    aws cloudformation deploy --stack-name "$PILA" \
      --template-file "$RAIZ/infra/aws/plantilla.yaml" \
      --capabilities CAPABILITY_IAM \
      --parameter-overrides CorreoAlertas="$correo" PresupuestoUSD="${3:-25}" \
        VpcId="$vpc" Subredes="$subredes" \
        DiasGlacier="${DIAS_GLACIER:-30}" DiasExpiracion="${DIAS_EXPIRACION:-0}" \
        MaxVcpus="${MAX_VCPUS:-48}"
    # (deploy reusa el valor anterior de lo que no se pasa: por eso van siempre explícitos)
    aws cloudformation describe-stacks --stack-name "$PILA" \
      --query 'Stacks[0].Outputs' --output table
    echo "Revisa $correo: AWS pide confirmar la suscripción a las alertas."
    ;;

  llaves)
    # SSM Parameter Store estándar es gratis y cifra con la llave de AWS por defecto
    set -a; . "$RAIZ/.env"; set +a
    for par in "cdse-access-key:CDSE_S3_ACCESS_KEY" "cdse-secret-key:CDSE_S3_SECRET_KEY"; do
      nombre="${par%%:*}"; var="${par#*:}"
      valor=$(printf %s "${!var:-}" | tr -d '\r')  # .env guardado en Windows trae CRLF
      [ -n "$valor" ] || { echo "falta $var en .env" >&2; exit 1; }
      aws ssm put-parameter --name "/cdcol-fm/$nombre" --type SecureString --overwrite \
        --value "$valor" >/dev/null
      echo "/cdcol-fm/$nombre listo"
    done
    ;;

  imagen)
    uri=$(salida Imagen)
    commit=$(commit_actual "${DENTRO_CALCULO[@]}")
    echo "Commit de la imagen: $commit"
    aws ecr get-login-password | docker login --username AWS --password-stdin "${uri%%/*}"
    # Fargate corre x86_64; --platform evita una imagen ARM si se construye en un Mac M
    docker build --platform linux/amd64 --build-arg CDCOL_COMMIT="$commit" \
      -t "$uri:latest" -t "$uri:${commit:0:7}" "$RAIZ"
    # solo las dos etiquetas de esta imagen: --all-tags volvía a subir todas las etiquetas viejas
    # que quedaban en el computador, y ECR (que guarda las 3 últimas) podía borrar la buena
    docker push "$uri:latest"
    docker push "$uri:${commit:0:7}"
    ;;

  lanzar|probar)
    if [ "$1" = probar ]; then zona=macarena; mes=2024-01; bloques=x479_y182
    else zona="${2:?uso: lanzar ZONA MES [BLOQUES] [con|sin]}"; mes="${3:?falta MES}"
      bloques="${4:-todos}"; fi
    radar="${5:-con}"  # sin = solo óptico (ard_s2_mensual)
    aws batch submit-job --job-name "ard-$zona-$mes" \
      --job-queue "$(salida Cola)" --job-definition cdcol-ard-mes \
      --parameters "{\"zona\": \"$zona\", \"mes\": \"$mes\", \"bloques\": \"$bloques\", \"radar\": \"$radar\"}" \
      --query jobId --output text
    echo "Sigue el avance con: $0 estado"
    ;;

  lanzar-optico)
    # sin radar no hay nada compartido entre bloques: el mes se reparte en trabajos de
    # POR_TRABAJO bloques que corren a la vez (producto ard_s2_mensual)
    zona="${2:?uso: lanzar-optico ZONA MES [POR_TRABAJO]}"; mes="${3:?falta MES}"
    por="${4:-12}"
    # los bloques de la zona (cdcol bloques --json) en grupos de POR_TRABAJO, uno por línea
    grupos=$(PYTHONPATH="$RAIZ/src" python -m cdcol_fm bloques "$zona" --json \
      | python -c "import json, sys; ids = json.load(sys.stdin); n = int(sys.argv[1]);
[print(','.join(ids[i:i + n])) for i in range(0, len(ids), n)]" "$por" | tr -d '\r')
    i=0
    for bloques in $grupos; do
      i=$((i + 1))
      aws batch submit-job --job-name "s2-$zona-$mes-g$i" \
        --job-queue "$(salida Cola)" --job-definition cdcol-ard-mes \
        --parameters "{\"zona\": \"$zona\", \"mes\": \"$mes\", \"bloques\": \"$bloques\", \"radar\": \"sin\"}" \
        --query jobId --output text
    done
    echo "$i trabajos de $mes. Sigue el avance con: $0 estado"
    ;;

  estado)
    for s in RUNNABLE STARTING RUNNING SUCCEEDED FAILED; do
      aws batch list-jobs --job-queue cdcol-fm --job-status "$s" \
        --query "jobSummaryList[:5].[jobName,status,statusReason]" --output text
    done
    echo "Registros: $0 registros"
    ;;

  registros)
    aws logs tail /cdcol-fm/batch --follow
    ;;

  inventario)
    # bloques, escenas, horas y gigas por mes, leídos de S3, dentro de la página de avances.
    # Corre con el Python local (el de las pruebas); después: commit y web-publicar
    zona="${2:-macarena}"
    PYTHONPATH="$RAIZ/src" python -X utf8 -c "from cdcol_fm.cli import app; app()" \
      inventario "$zona" --raiz "s3://$(salida Bucket)/zonas" --pagina "$RAIZ/docs/avances/borrador.html"
    ;;

  avance)
    zona="${2:?uso: avance ZONA}"
    echo "bloques listos  mes      producto"
    aws s3 ls "s3://$(salida Bucket)/zonas/$zona/" --recursive \
      | awk -F/ '/item\.json$/ {print $5 "  " $3}' | sort -k2 | uniq -c
    ;;

  medicion)
    zona="${2:?uso: medicion ZONA MES}"; mes="${3:?falta MES}"
    aws s3 cp "s3://$(salida Bucket)/zonas/$zona/mediciones/$mes.json" -
    ;;

  web-llave)
    set -a; . "$RAIZ/.env"; set +a
    valor=$(printf %s "${ANTHROPIC_API_KEY:-}" | tr -d '\r')
    [ -n "$valor" ] || { echo "falta ANTHROPIC_API_KEY en .env" >&2; exit 1; }
    aws ssm put-parameter --name /cdcol-fm/anthropic-api-key --type SecureString --overwrite \
      --value "$valor" >/dev/null
    echo "/cdcol-fm/anthropic-api-key listo"
    ;;

  web)
    aws ssm get-parameter --name /cdcol-fm/anthropic-api-key >/dev/null 2>&1 \
      || { echo "Primero: $0 web-llave" >&2; exit 1; }
    # 1. la pila sin tocar la función (la primera vez crea el repositorio de la imagen)
    previa=$(aws cloudformation describe-stacks --stack-name "$PILA_WEB" \
      --query "Stacks[0].Parameters[?ParameterKey=='ImagenWeb'].ParameterValue" \
      --output text 2>/dev/null || true)
    [ "$previa" = "None" ] && previa=""
    echo "1/3 Pila $PILA_WEB"
    desplegar_web "$previa"
    # 2. la imagen. --provenance=false: Lambda no acepta el índice OCI que agrega buildx
    uri=$(salida Imagen "$PILA_WEB")
    commit=$(commit_actual "${DENTRO_WEB[@]}")
    echo "2/3 Imagen (commit $commit)"
    aws ecr get-login-password | docker login --username AWS --password-stdin "${uri%%/*}"
    docker build --platform linux/amd64 --provenance=false --build-arg CDCOL_COMMIT="$commit" \
      -f "$RAIZ/infra/aws/web.Dockerfile" -t "$uri:${commit:0:7}" "$RAIZ"
    docker push "$uri:${commit:0:7}"
    digest=$(aws ecr describe-images --repository-name cdcol-fm-web \
      --image-ids imageTag="${commit:0:7}" --query 'imageDetails[0].imageDigest' --output text)
    # 3. la función con esa imagen (por digest: cada versión es un cambio) y la página
    echo "3/3 Función y página"
    desplegar_web "$uri@$digest"
    publicar_web
    echo "Para dar acceso: $0 usuario CORREO"
    ;;

  web-publicar)
    publicar_web
    ;;

  usuario)
    correo="${2:?uso: usuario CORREO}"
    aws cognito-idp admin-create-user --user-pool-id "$(salida Usuarios "$PILA_WEB")" \
      --username "$correo" --desired-delivery-mediums EMAIL \
      --user-attributes Name=email,Value="$correo" Name=email_verified,Value=true >/dev/null
    echo "$correo creado: le llega un correo con una contraseña temporal (vence en 7 días)."
    ;;

  dominio)
    # dominio propio para la página: zona en Route 53, certificado en us-east-1 (CloudFront solo
    # usa certificados de ahí) y el dominio en CloudFront, Cognito, la API y el DNS. Se puede
    # correr varias veces: retoma donde quedó
    dominio="${2:?uso: dominio DOMINIO (p. ej. alejandrarojas.co)}"
    # en Windows la CLI termina las líneas en \r: se quita para que no entre a ids ni al JSON
    zona=$(aws route53 list-hosted-zones-by-name --dns-name "$dominio" \
      --query "HostedZones[?Name=='$dominio.'].Id|[0]" --output text | tr -d '\r')
    if [ -z "$zona" ] || [ "$zona" = None ]; then
      zona=$(aws route53 create-hosted-zone --name "$dominio" \
        --caller-reference "cdcol-fm-$(date +%s)" --query HostedZone.Id --output text | tr -d '\r')
      echo "Zona DNS creada en Route 53 ($zona)"
    fi
    zona="${zona##*/}"
    echo "Servidores de nombres que van en Hostinger (Dominios > $dominio > DNS / Nameservers):"
    aws route53 get-hosted-zone --id "$zona" --query "DelegationSet.NameServers" --output text \
      | tr -d '\r' | tr '\t' '\n' | sed 's/^/  /'

    cert=$(aws acm list-certificates --region us-east-1 \
      --certificate-statuses ISSUED PENDING_VALIDATION \
      --query "CertificateSummaryList[?DomainName=='$dominio'].CertificateArn|[0]" --output text \
      | tr -d '\r')
    if [ -z "$cert" ] || [ "$cert" = None ]; then
      cert=$(aws acm request-certificate --region us-east-1 --domain-name "$dominio" \
        --subject-alternative-names "www.$dominio" --validation-method DNS \
        --query CertificateArn --output text | tr -d '\r')
      echo "Certificado pedido; esperando sus registros de validación..."
      sleep 15
    fi
    # los registros con que ACM comprueba que el dominio es tuyo, en la zona (idempotente)
    aws acm describe-certificate --region us-east-1 --certificate-arn "$cert" \
      --query "Certificate.DomainValidationOptions[].ResourceRecord.[Name,Value]" --output text \
      | tr -d '\r' | sort -u | while read -r nombre valor; do
        [ -n "$nombre" ] || continue
        aws route53 change-resource-record-sets --hosted-zone-id "$zona" --change-batch \
          "{\"Changes\":[{\"Action\":\"UPSERT\",\"ResourceRecordSet\":{\"Name\":\"$nombre\",\"Type\":\"CNAME\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"$valor\"}]}}]}" \
          >/dev/null
      done
    estado=$(aws acm describe-certificate --region us-east-1 --certificate-arn "$cert" \
      --query Certificate.Status --output text | tr -d '\r')
    if [ "$estado" != ISSUED ]; then
      echo "Certificado: $estado. Pon los servidores de nombres de arriba en Hostinger y vuelve"
      echo "a correr '$0 dominio $dominio' cuando el DNS cambie (de minutos a unas horas)."
      exit 0
    fi
    echo "Certificado emitido. Conectando $dominio a la página..."
    aws cloudformation deploy --stack-name "$PILA_WEB" \
      --template-file "$RAIZ/infra/aws/web.yaml" \
      --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
      --parameter-overrides DominioPropio="$dominio" CertificadoArn="$cert" ZonaDns="$zona"
    publicar_web
    ;;

  web-registros)
    aws logs tail /aws/lambda/cdcol-fm-web --follow
    ;;

  *)
    sed -n '2,22p' "$0"; exit 1 ;;
esac
