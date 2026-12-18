use pyo3::prelude::*;

#[pyfunction]
fn length(start: i64, end: i64) -> i64 {
    datafusion_bio_function_tiny::length(start, end)
}

#[pymodule]
fn polars_bio(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(length, m)?)
}
