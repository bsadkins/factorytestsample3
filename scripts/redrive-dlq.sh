#!/usr/bin/env bash
# Start a managed SQS redrive, or recover a failed Step Functions attempt.
set -euo pipefail

usage() {
  echo "Usage: bash scripts/redrive-dlq.sh --source-arn <native-dlq-arn> [--rate 10] [--execute]"
  echo "       bash scripts/redrive-dlq.sh --workflow --failure-queue-url <url> --summary-queue-url <url> [--raw-bucket <name>] [--max-messages 10] [--execute]"
}

if [[ ${1:-} == --workflow ]]; then
  shift
  script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  exec "${CASE_INSIGHTS_PYTHON:-python3}" "${script_dir}/redrive_workflow.py" "$@"
fi

source_arn=""
rate=10
execute=false
while (( $# )); do
  case "$1" in
    --source-arn) source_arn="${2:?Missing source ARN}"; shift 2 ;;
    --rate) rate="${2:?Missing rate}"; shift 2 ;;
    --execute) execute=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done

if [[ ! $source_arn =~ ^arn:aws:sqs:([a-z0-9-]+):[0-9]{12}:CaseInsights-(ActiveAccounts|Annotation|Summary)Dlq-[a-z0-9-]+$ ]]; then
  echo "Provide an ARN for a native Case Insights SQS DLQ. For WorkflowDlq, use --workflow." >&2
  exit 2
fi
region="${BASH_REMATCH[1]}"
if [[ ! $rate =~ ^[1-9][0-9]{0,2}$ ]] || (( rate > 500 )); then
  echo "Rate must be between 1 and 500 messages/second." >&2
  exit 2
fi
if [[ $execute != true ]]; then
  echo "Dry run. Add --execute to move messages to their original source queues."
  exit 0
fi

AWS_PAGER="" aws sqs start-message-move-task --region "$region" --source-arn "$source_arn" \
  --max-number-of-messages-per-second "$rate"
