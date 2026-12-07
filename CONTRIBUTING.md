# Contributing to compute-cli

Thank you for your interest in contributing to **compute-cli**, a project by **Simvia SAS** ! We welcome contributions from everyone, whether it's reporting bugs, suggesting features, improving documentation, or submitting code.

Please take a moment to review this document to understand how you can contribute effectively.

---

## Code of Conduct
By participating in this project, you agree to abide by our [Code of Conduct](CODE_OF_CONDUCT.md). Please read it to ensure a positive and inclusive environment for everyone.

---

## How Can I Contribute?

### Reporting Bugs
- **Check existing issues**: Before opening a new issue, search the [issue tracker](https://github.com/simvia-tech/compute-cli/issues) to avoid duplicates.
- **Open a new issue**: If the bug hasn't been reported, create a new issue with a clear title and description. Include:
  - Steps to reproduce the issue: the command you ran, without your API key.
  - Expected and actual behavior.
  - The output of the command, if applicable.
  - Your environment (OS, Python version, `cp-cli -V`).

### Suggesting Features
- Open an issue with the label `enhancement`.
- Describe the feature, its use case, and why it would be beneficial.
- Include examples or references if possible.

### Improving Documentation
- Fix typos, clarify instructions, or add missing details.
- Open a pull request (PR) with your changes to the [README](README.md) or the help texts of the commands.

### Submitting Code
1. **Fork the repository** and create a new branch from `main`.
2. **Follow the project's coding style**: PEP 8 with 120 columns, checked by `ruff`, and strict type checking with `mypy`.
3. **Write tests** for new features or bug fixes, in `tests/`.
4. **Commit your changes** with a descriptive message in the imperative (e.g., `Retry GET requests on 502/503/504`).
5. **Open a pull request** to the `main` branch. Include:
   - A clear title and description of the changes.
   - Reference any related issues (e.g., `fixes #123`).

### Development setup

Please refer to the [Development section of the README](README.md#development) to setup your development environment.

### Pull Request Guidelines

Ensure your code passes the tests, `ruff` and `mypy` (see the [README](README.md#development)).
Keep PRs focused and concise. Large changes should be broken into smaller PRs.
A maintainer will review your PR and may request changes.

### Recognition
All contributors will be acknowledged in the project's [README](README.md) file.

### Contact
For questions or feedback, open a [GitHub issue](https://github.com/simvia-tech/compute-cli/issues/new) or reach us through the contact form of our website: [https://simvia.tech/fr#contact](https://simvia.tech/fr#contact).
