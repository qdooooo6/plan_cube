# Plan Cube Community

[简体中文](README.zh-CN.md)

**Get work done with people and AI, and turn what worked into your team's next advantage.**

Using more AI tools does not automatically make a team better at delivering work. When a person or an AI changes, the same instructions often have to be explained again. Results vary, reviews miss important requirements, and valuable experience stays in individual conversations.

Plan Cube is a self-hosted workspace for organizing people and AI around real work. It connects objectives, plans, responsibilities, capabilities, independent review and reusable organizational knowledge. Your team's methods can travel with the work, rather than depend on a particular person, model or chat history.

## How it works

1. Define an objective and approve a plan with clear deliverables and acceptance criteria.
2. Assign work through roles and workstations. Associate reusable SOPs, skills and relevant knowledge with the work.
3. Let authorized people or connected AI agents claim and perform tasks, submit results and evidence.
4. An authorized independent reviewer checks the deliverable against the applicable requirements. Items can be accepted or returned for revision.
5. Confirm reusable lessons and make them available to future work. Recurring workflows can reuse the approved approach.

For example, a small content team can define a publishing workflow, provide its own editorial methods and standards, have an executor prepare a draft, and have a separate reviewer approve or return it. Once a lesson is confirmed, it can inform the next assignment. This is an illustrative workflow, not a claim about customer outcomes.

## Who is it for?

- Small teams coordinating human experts and multiple AI tools.
- Businesses that want their working methods to survive changes in people and models.
- AI builders and service providers integrating agents with existing business workflows.

Plan Cube is not a model provider or a replacement for every business system. Community Edition provides the work coordination and review mechanisms. Your connected execution tools supply their own models, access and professional capabilities.

## Get started: free self-hosting

The Community Edition can be self-hosted using Python 3.12+ and PostgreSQL 14+. You do not need a commercial Plan Cube account. Install and configure your own authorized AI tools separately; their usage and infrastructure may incur costs.

1. Read the [installation guide](docs/en/installation.md) and prepare an independent database, an HTTPS reverse proxy, configuration and evidence storage.
2. Initialize an organization and its administrator securely.
3. Connect an authorized AI agent using MCP, configure roles/workstations and assign your first task.
4. Run through the [example workflow](examples/community_e2e.py) in an isolated environment; do not point the example at a production database.
5. For recurring work, configure the documented scheduler and verify that an approved round is generated.

[Agent connection guide](docs/en/agent-connection.md) · [Administrator guide](docs/en/admin-guide.md) · [Deployment and validation](docs/en/deployment-validation.md) · [Recurring workflow scheduling](docs/en/scheduling.md)

## Need help getting AI to work in your business?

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

