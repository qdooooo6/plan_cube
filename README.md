# Plan Cube Community

[简体中文](README.zh-CN.md)

**A workspace for teams to get work done with people and AI.**

Get real work done together, then keep what worked so your team can use it next time.

Your team may already use AI for writing, design, development or business operations. Yet someone still has to explain requirements, coordinate work and check the results. When a person or model changes, useful methods can disappear into old conversations.

Plan Cube is self-hosted and helps teams address three practical questions:

- **Team management:** Who does what, who is accountable, and what is each person or AI allowed to do?
- **Delivery:** How can different people, AI tools and specialist software work toward the same goal and deliver a usable result?
- **Team growth:** How can useful experience and working methods stay with the team when people or models change?

Configure six kinds of working resources as needed: workstations, methods (SOPs), skills, knowledge, tools and project templates. Combine and adjust these resources for the work at hand. Models, executable skills and external tools still need to be configured and verified in their authorized execution environments; Plan Cube does not automatically provide those specialist capabilities.

## How it works

1. Define an objective and approve a plan with clear deliverables and acceptance criteria.
2. Assign work through roles and workstations. Associate reusable SOPs, skills and relevant knowledge with the work.
3. Let authorized people or connected AI agents claim and perform tasks, submit results and evidence.
4. An authorized independent reviewer checks the deliverable against the applicable requirements. Items can be accepted or returned for revision.
5. Confirm reusable lessons and make them available to future work. Recurring workflows can reuse the approved approach.

For example, a small content team can define a publishing workflow, provide its own editorial methods and standards, have an executor prepare a draft, and have a separate reviewer approve or return it. Once a lesson is confirmed, it can inform the next assignment. This is an illustrative workflow, not a claim about customer outcomes.

## Who is it for?

- Project teams and founders already using multiple AI tools.
- Studios, content teams and professional services teams with clear deliverables.
- Teams connecting AI to existing systems, and AI builders or service providers working on client projects.

Plan Cube is not a model provider or a replacement for every business system. Community Edition provides the work coordination and review mechanisms. Your connected execution tools supply their own models, access and professional capabilities.

## Get started: free self-hosting

The Community Edition can be self-hosted using Python 3.12+ and PostgreSQL 14+. You do not need a commercial Plan Cube account. Install and configure your own authorized AI tools separately; their usage and infrastructure may incur costs.

1. Read the [installation guide](docs/en/installation.md) and prepare an independent database, an HTTPS reverse proxy, configuration and evidence storage.
2. Initialize an organization and its administrator securely.
3. Connect an authorized AI agent using MCP, configure roles/workstations and assign your first task.
4. Run through the [example workflow](examples/community_e2e.py) in an isolated environment; do not point the example at a production database.
5. For recurring work, configure the documented scheduler and verify that an approved round is generated.

[Agent connection guide](docs/en/agent-connection.md) · [Administrator guide](docs/en/admin-guide.md) · [Deployment and validation](docs/en/deployment-validation.md) · [Recurring workflow scheduling](docs/en/scheduling.md)

## Need help putting AI to work in your team?

The software is available for self-hosting. Commercial services are optional and scoped separately.

| If you need | We can discuss |
| --- | --- |
| A working installation rather than another setup project | Deployment, configuration, onboarding, backup, upgrade and maintenance services. |
| AI working with systems your company already uses | Assessing a specific workflow, authorized integration with existing software, and implementation within agreed boundaries. |
| A more reliable way to deliver professional work with AI | Configuring workstations, SOPs, skills, acceptance criteria and a pilot workflow with observable deliverables. |
| A technical partner for a real customer project | Joint delivery with AI consultancies, software vendors and service providers; responsibilities, deliverables and fees agreed per project. |

Tell us what your team is trying to get done, what systems or AI tools you already use, and where you need help. You do not need to send customer records, credentials or confidential documents with your initial inquiry.

**Let's talk:** scan the WeChat QR code to discuss implementation or partnership, or email [qdooooo1206@gmail.com](mailto:qdooooo1206@gmail.com).

<img src="assets/wechat-business.png" alt="WeChat contact QR code for Plan Cube" width="220">

## Feedback and contributions

Use [GitHub Issues](https://github.com/qdooooo6/plan_cube/issues) for reproducible bugs, improvement ideas and non-sensitive technical questions. Please describe your environment, expected behavior and actual behavior. Do not publish access tokens, customer data or private production logs. For a technical integration or business collaboration, use the contact channel above.

## License and trademark

Community Edition is intended to be distributed under the license provided in [LICENSE](LICENSE). See [NOTICE](NOTICE) for attribution and trademark information. The code license does not grant rights to impersonate the project or use its official branding. Commercial support, proprietary business-specific capabilities and customer-specific configurations are separate from the community code.

