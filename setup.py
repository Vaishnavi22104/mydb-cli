from setuptools import setup, find_packages

setup(
    name='mydb-cli',
    version='0.2.0',
    packages=find_packages(),
    include_package_data=True,
    py_modules=['main', 'studio', 'history_manager'],
    install_requires=[
        'click>=8.1.7',
        'mysql-connector-python>=8.0.33',
        'tabulate>=0.9.0',
        'pandas>=2.2.0',
        'reportlab>=4.0.4',
        'streamlit>=1.35.0',
        'plotly>=5.18.0',
        'networkx>=3.2.1',
        'google-generativeai>=0.8.0',
    ],
    entry_points={
        'console_scripts': [
            'mydb-cli=main:cli',
        ],
    },
)
