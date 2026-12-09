"""Definitions shared by prompt rendering, validation, and operator documentation."""

import argparse
from collections.abc import Mapping

RCA: dict[str, str] = {
    "Customer Question": "A request for guidance or clarification, not a defect.",
    "Limit reached": "An explicit resource count, size or service quota was reached.",
    "Development Issue": "A defect or configuration mistake in customer application code.",
    "Customer Release": "A customer deployment, change or rollback caused the issue.",
    "Lack Monitoring": "Missing or ineffective monitoring delayed detection or diagnosis.",
    "Customer Dependency": "A customer-controlled or third-party dependency failed.",
    "Throttling": "Requests were limited by an API or runtime rate limit.",
    "Feature Request": "The customer requested behaviour explicitly not offered by the service.",
    "Exceeding Capability": "The design or workload exceeded a supported operating capability.",
    "Security Issue": "Authentication, authorisation, exposure or another security issue was primary.",
    "Transient Issues": "Temporary symptoms recovered without a confirmed persistent cause.",
    "ICE Error": "AWS could not allocate requested resources due to insufficient capacity.",
    "Service Event": "An AWS service event affected multiple resources or customers.",
    "AWS Release": "An AWS-managed change or release caused the issue.",
    "AWS Single Component Failure": "An isolated AWS-managed component failed.",
    "Upgrade Management": "An upgrade, migration or version compatibility issue was primary.",
}

LIFECYCLE: dict[str, str] = {
    "Anomaly Detection": "Identify unexpected deviations from learned baselines.",
    "Alarming": "Alert responders with actionable thresholds and escalation.",
    "AB Testing": "Compare variants safely with controlled experiments.",
    "Architecture": "Design service boundaries and components to meet reliability goals.",
    "Backup/DR": "Back up data and test recovery and disaster recovery procedures.",
    "CICD": "Automate reliable integration, deployment, validation and rollback.",
    "Code Review": "Review changes before release to catch defects and unsafe assumptions.",
    "Dependency Mapping": "Identify and understand upstream and downstream dependencies.",
    "Event Management": "Coordinate operational events, incidents and planned changes.",
    "Load Testing": "Validate behaviour under expected and peak workloads.",
    "Logging": "Capture searchable records that help explain behaviour and failures.",
    "Monitoring": "Observe service health and workload behaviour continuously.",
    "Performance Benchmarking": "Measure baselines and detect performance regressions.",
    "Resilience": "Build workload tolerance for disruptions and component failures.",
    "Run Books": "Provide tested instructions for routine operations and incident recovery.",
    "Training": "Build the practical skills teams need to operate services effectively.",
    "Fault Injection and GameDay": "Exercise failure scenarios in a controlled environment.",
    "Ops Reviews": "Review operating performance and follow up on systemic issues.",
    "Tracing": "Track requests across service boundaries to diagnose latency or failures.",
    "Risk Evaluation": "Assess likelihood and impact to prioritise preventive actions.",
}

UNCLASSIFIED = "Unclassified"


def definition_lines(categories: Mapping[str, str]) -> str:
    """Render the categories as one definition per line for the classifiers."""
    return "\n".join(f"- {name}: {definition}" for name, definition in categories.items())


def markdown() -> str:
    """Render source-of-truth tables for operator documentation."""
    sections = []
    for title, categories in (("RCA categories", RCA), ("Lifecycle categories", LIFECYCLE)):
        rows = "\n".join(f"| {name} | {definition} |" for name, definition in categories.items())
        sections.append(f"## {title}\n\n| Category | Definition |\n| --- | --- |\n{rows}")
    return "\n\n".join(sections)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markdown", action="store_true", required=True)
    parser.parse_args()
    print(markdown())
