# Development Guide

Unlike other Python projects that have attempted to work with the SDK, this library emphasizes:

- Low Coupling: Minimize dependencies between components for easier maintenance and testing.

- Composition Over Inheritance: Prefer composition to build flexible and reusable components.

- Fully Typed: Utilize type annotations throughout the codebase for better clarity and type safety. This ensures great editor support, with code completion, leading to less time spent debugging.

- Fully Tested: Ensure robust functionality through comprehensive testing.



## Setting Up the Development Environment

To set up the development environment for this project, follow these steps:

1. Clone the repository from GitHub:
   ```sh
   git clone https://github.com/yourusername/your_package_name.git
   cd your_package_name
   ```

2. Install uv (CI uses version 0.13.6), then synchronize the locked development environment:
   ```sh
   uv sync --locked --python 3.10
   ```

3. Install the pre-commit Git hook (once per clone):
   ```sh
   uv run --locked --python 3.10 pre-commit install
   ```

## Code quality checks

Run the same checks as the Quality Checks workflow before opening a pull request:

```sh
uv run --locked --python 3.10 pre-commit run --all-files --show-diff-on-failure
```

The hooks check file hygiene, configuration syntax, workflow syntax (actionlint),
lockfile consistency, Ruff linting and formatting, and strict Mypy typing of
`streamdeck/`. Ruff and Mypy check the full repository/configured SDK scope,
not just the staged Python files. They use the versions in `uv.lock` and the
Python 3.10 environment to match the minimum supported Python version.

Ruff hooks are validation-only. They never apply fixes automatically. To make
intentional fixes and formatting changes, run:

```sh
uv run --locked --python 3.10 ruff check --fix .
uv run --locked --python 3.10 ruff format .
```

Review and stage any edits before retrying the commit. The whitespace and
end-of-file hooks may make small corrections and stop the commit for review.
The first hook run needs network access to install the pinned external hooks
and their isolated environments (including actionlint's Go toolchain if needed).

The Quality Checks workflow runs independently of the `READY TO TEST` label on
pull requests, on pushes to `main`, and on manual dispatch. The existing test
and packaging workflow retains its separate policy and Python-version matrix.

## Running Tests

To run the test suite, use the following command:

```sh
uv run --locked python -m pytest
```

This will run all tests located in the `tests/` directory.

### Running Tests with multiple Python versions

CI tests Python 3.10–3.15. Create an environment for the Python version you want,
then install the locked dependencies and run pytest:

```sh
uv sync --locked --python 3.15
uv run --locked python -m pytest
```

### Running Tests with Coverage

To run the tests and generate coverage reports, use the following command:

```sh
pytest --cov=streamdeck --cov-report=xml --cov-report=html --cov-report=term --junit-xml=reports/xunit-results.xml
```

- **`--cov=streamdeck`**: Measure test coverage for the `streamdeck` package.
- **`--cov-report=xml`**: Generate an XML report of the coverage (used for CI/CD tools).
- **`--cov-report=html`**: Generate an HTML report for visualizing coverage.
- **`--cov-report=term`**: Display coverage summary in the terminal.
- **`--junit-xml=reports/xunit-results.xml`**: Generate a JUnit-style XML report of the test results.

The coverage reports will be saved in the `reports/` directory.



## Building the Package

To build the package, run the following command:

```sh
python -m build
```

This will create the distribution files in the `dist/` directory.


## Building in Editable Mode from Source

To test the project while actively developing it from another plugin project directory, you can build it in editable mode:

```bash
python -m pip install -e <python-streamdeck-plugin-sdk project directory> --config-settings editable_mode=strict
```

The `--config-settings editable_mode=strict` option enforces stricter checks on the source structure, making it easier to identify problems early on and helps code editors and static checkers work more effectively.

Additionally, you can add a line to your plugin project's dependencies file to include the SDK in editable mode:

```
-e <python-streamdeck-plugin-sdk project directory>
```

This allows the SDK to be installed when running your plugin on the Stream Deck.


## Publishing to PyPI

To publish the package to PyPI, ensure you have the correct credentials and run:

```sh
python -m twine upload dist/*
```

Make sure you have set the `TWINE_USERNAME` and `TWINE_PASSWORD` environment variables or have them configured in your `.pypirc` file.
