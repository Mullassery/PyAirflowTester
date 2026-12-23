"""Real failures of known shape, to check the analyzer against."""

from datetime import datetime, timedelta

from airflow import DAG

try:
    from airflow.providers.standard.operators.bash import BashOperator
    from airflow.providers.standard.operators.python import PythonOperator
except ImportError:
    from airflow.operators.bash import BashOperator
    from airflow.operators.python import PythonOperator


def _n(ctx):
    return int(ctx["run_id"].rsplit("_", 1)[-1])


def load(**ctx):
    if _n(ctx) % 2 == 0:
        raise ValueError("warehouse refused")


def wobbly(**ctx):
    if ctx["ti"].try_number == 1:
        raise RuntimeError("first try fails")


def fine(**ctx):
    pass


with DAG("shop", start_date=datetime(2026, 1, 1), schedule=None, catchup=False) as dag:
    extract = PythonOperator(task_id="extract", python_callable=fine)
    load_ = PythonOperator(task_id="load", python_callable=load)
    dbt = BashOperator(task_id="dbt", bash_command="echo dbt run --select orders")
    report = PythonOperator(task_id="report", python_callable=fine)
    flaky = PythonOperator(
        task_id="flaky", python_callable=wobbly, retries=1, retry_delay=timedelta(seconds=1)
    )
    side = PythonOperator.partial(task_id="mapped", python_callable=fine).expand(op_kwargs=[{}, {}])
    extract >> load_ >> dbt >> report
    extract >> flaky
    extract >> side

with DAG("quiet", start_date=datetime(2026, 1, 1), schedule=None, catchup=False) as quiet:
    PythonOperator(task_id="only", python_callable=fine)

try:
    from airflow.providers.standard.operators.trigger_dagrun import TriggerDagRunOperator
    from airflow.providers.standard.sensors.external_task import ExternalTaskSensor
    from airflow.sdk import Asset as Dataset
except ImportError:
    from airflow.datasets import Dataset
    from airflow.operators.trigger_dagrun import TriggerDagRunOperator
    from airflow.sensors.external_task import ExternalTaskSensor

orders = Dataset("s3://shop/orders")
with dag:
    # Runs whatever happened upstream, and fails by itself then.
    cleanup = PythonOperator(task_id="cleanup", python_callable=load, trigger_rule="all_done")
    publish = PythonOperator(task_id="publish", python_callable=fine, outlets=[orders])
    report >> cleanup
    report >> publish
    publish >> TriggerDagRunOperator(task_id="start_next", trigger_dag_id="triggered")

with DAG("triggered", start_date=datetime(2026, 1, 1), schedule=None, catchup=False) as triggered:
    PythonOperator(task_id="t", python_callable=fine)
with DAG("consumer", start_date=datetime(2026, 1, 1), schedule=[orders], catchup=False) as consumer:
    PythonOperator(task_id="c", python_callable=fine)
with DAG("watcher", start_date=datetime(2026, 1, 1), schedule=None, catchup=False) as watcher:
    ExternalTaskSensor(task_id="wait", external_dag_id="consumer", external_task_id="c")
